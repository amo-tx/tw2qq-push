# -*- coding: utf-8 -*-
"""手机无障碍 APK 的故障转移待发队列（借出-确认模型）。

背景
----
Azure Windows VM 上的 NapCat 小号是注入式客户端，设备级风控会导致周期性掉线、
反复扫码。掉线期间 monitor 把直投失败的推文写进 data/relay_pending.json，
小号恢复后由 flush_relay_pending() 补投。

本模块让用户的**真机官方 QQ + 无障碍 APK** 也能作为消费者：小号在线时服务端
照常补投（手机 poll 到的队列为空）；小号掉线时手机领走消息、用官方 QQ 发到群。

防双发（最重要）
----------------
手机 poll 时把条目从 relay_pending.json **原子借出**到 phone_outbox.json，
服务端的 flush_relay_pending() 只读 relay_pending，因此看不到被借走的条目，
不可能与手机同时投同一条。手机 ack 成功 → 彻底删除；失败/超时 → release 归
还 relay_pending，交回服务端续投。整个链路不存在「两边都发」的窗口。

媒体
----
relay_pending 里的 images/videos 是服务端本地绝对路径，手机无法访问。poll 时
转换成 ``<host>/api/phone/media/<basename>?sharecode=...`` 下载 URL，由
/api/phone/media 端点从 data/media 提供（只取 basename，防目录穿越）。

本模块不修改 monitor，也不参与推送决策，纯数据搬运，可独立单测。
"""
import json
import logging
import os
import time
import uuid
from pathlib import Path

CLAIM_TTL = 900          # 借出后 15 分钟未 ack 自动归还
MAX_ITEMS = 100          # 队列长度上限，与 monitor 一致


class PhoneOutbox:
    def __init__(self, base_dir):
        self.base = Path(base_dir)
        self.pending = self.base / "data" / "relay_pending.json"
        self.outbox = self.base / "data" / "phone_outbox.json"
        self.media_dir = self.base / "data" / "media"

    # ---------- 底层读写 ----------
    @staticmethod
    def _load(path):
        try:
            v = json.loads(Path(path).read_text(encoding="utf-8"))
            return v if isinstance(v, list) else []
        except Exception:
            return []

    @staticmethod
    def _save(path, items):
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")

    # ---------- 超时归还 ----------
    def _expire(self, outbox_items):
        now = time.time()
        keep, back = [], []
        for it in outbox_items:
            if now - float(it.get("_claimed_ts") or 0) > CLAIM_TTL:
                b = {k: v for k, v in it.items() if not k.startswith("_")}
                b["at_ts"] = it.get("_orig_at_ts") or b.get("at_ts") or now
                b["last_try_ts"] = now
                back.append(b)
                logging.info("[phone] 借出超时归还：%s %s", it.get("name"), it.get("id"))
            else:
                keep.append(it)
        if back:
            pend = self._load(self.pending)
            pend.extend(back)
            self._save(self.pending, pend[-MAX_ITEMS:])
        return keep

    # ---------- 对外 API ----------
    def poll(self, device="", limit=3, media_base="", sharecode=""):
        """手机领取待发消息：从 relay_pending 借出到 outbox。"""
        try:
            limit = max(1, min(10, int(limit)))
        except (TypeError, ValueError):
            limit = 3
        outbox = self._expire(self._load(self.outbox))
        pend = self._load(self.pending)
        if not pend:
            self._save(self.outbox, outbox)
            return {"ok": True, "items": [], "queued": len(outbox)}

        n = min(limit, len(pend))
        borrowed, rest = pend[:n], pend[n:]
        now = time.time()
        for it in borrowed:
            it["_claim"] = uuid.uuid4().hex[:16]
            it["_claimed_ts"] = now
            it["_orig_at_ts"] = it.get("at_ts") or now
            it["_device"] = str(device or "")[:60]
        self._save(self.pending, rest)
        self._save(self.outbox, outbox + borrowed)
        items = [self._to_phone(it, media_base, sharecode) for it in borrowed]
        logging.info("[phone] 借出 %d 条给设备 %s", n, device or "?")
        return {"ok": True, "items": items, "queued": len(outbox) + n}

    def _to_phone(self, it, media_base, sharecode):
        def url(p):
            name = os.path.basename(str(p))
            return "%s/api/phone/media/%s?sharecode=%s" % (
                (media_base or "").rstrip("/"), name, sharecode or "")
        gids = it.get("groups") or []
        return {
            "claim": it.get("_claim", ""),
            "id": str(it.get("id") or ""),
            "name": str(it.get("name") or ""),
            "group": str(gids[0]) if gids else "",
            "text": str(it.get("text") or ""),
            "images": [url(x) for x in (it.get("images") or [])],
            "videos": [url(x) for x in (it.get("videos") or [])],
        }

    def ack(self, claim):
        """手机发送成功：确认删除，不会回到任何队列。"""
        claim = str(claim or "")
        outbox = self._load(self.outbox)
        left = [x for x in outbox if x.get("_claim") != claim]
        removed = len(outbox) - len(left)
        self._save(self.outbox, left)
        if removed:
            logging.info("[phone] ack 成功，移除 %d 条", removed)
        return {"ok": bool(removed), "removed": removed}

    def release(self, claim):
        """手机发送失败：归还 relay_pending，交回服务端续投。"""
        claim = str(claim or "")
        outbox = self._load(self.outbox)
        hit = [x for x in outbox if x.get("_claim") == claim]
        left = [x for x in outbox if x.get("_claim") != claim]
        if not hit:
            self._save(self.outbox, left)
            return {"ok": False, "error": "claim 不存在或已超时归还"}
        pend = self._load(self.pending)
        now = time.time()
        for it in hit:
            b = {k: v for k, v in it.items() if not k.startswith("_")}
            b["tries"] = int(it.get("tries") or 0) + 1
            b["last_try_ts"] = now
            b["at_ts"] = it.get("_orig_at_ts") or b.get("at_ts") or now
            pend.append(b)
        self._save(self.outbox, left)
        self._save(self.pending, pend[-MAX_ITEMS:])
        logging.info("[phone] release 归还 %d 条", len(hit))
        return {"ok": True, "released": len(hit)}

    def media_file(self, name):
        """按 basename 从 data/media 取文件，防目录穿越。"""
        name = os.path.basename(str(name or ""))
        if not name or name in (".", ".."):
            return None
        p = self.media_dir / name
        try:
            return p if p.is_file() else None
        except OSError:
            return None

    def status(self):
        outbox = self._expire(self._load(self.outbox))
        return {
            "ok": True,
            "pending": len(self._load(self.pending)),
            "outbox": len(outbox),
            "claim_ttl": CLAIM_TTL,
        }
