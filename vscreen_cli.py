#!/usr/bin/env python3
"""Unified CLI entrypoint for virtual_screen."""

from __future__ import annotations

import argparse
import json
import sys

from behavior import KinematicsRecorder, WubiEncoder, generate_mouse_path
from ocr import KeyframeExtractor, run_ocr
from platform_iface.bridge import PlatformBridge
from rag import RAGIndex
from scheduler import SchedulerAPI
from security import collect_fingerprint, load_baseline, save_baseline, verify_against_baseline


def main() -> int:
    ap = argparse.ArgumentParser(description="virtual_screen AI desktop proxy CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("probe", help="Probe platform capabilities and TCC permissions")
    sub.add_parser("fingerprint", help="Print hashed machine fingerprint (no raw values)")

    p_init = sub.add_parser("init-baseline", help="Initialize machine fingerprint baseline file")
    p_init.add_argument("path")

    p_ver = sub.add_parser("verify-baseline", help="Verify current machine against baseline file")
    p_ver.add_argument("path")

    p_ocr = sub.add_parser("ocr", help="Run local OCR on an image file")
    p_ocr.add_argument("image")

    p_demo = sub.add_parser("demo", help="Run safe end-to-end dry-run demo of core + scheduler")
    p_demo.add_argument("--image", default=None, help="Optional PNG image to run OCR + RAG on")

    args = ap.parse_args()

    if args.cmd == "probe":
        print(json.dumps(PlatformBridge().probe_capabilities(), ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "fingerprint":
        fp = collect_fingerprint()
        print(json.dumps({
            "ok": fp.ok,
            "status": fp.status,
            "platform": fp.platform,
            "fingerprint": fp.fingerprint,
            "components": list(sorted(fp.component_hashes)),
            "meta": fp.meta,
        }, ensure_ascii=False, indent=2))
        return 0 if fp.ok else 1

    if args.cmd == "init-baseline":
        base = save_baseline(args.path)
        print(json.dumps({"ok": True, "path": args.path, "fingerprint": base["fingerprint"]}, indent=2))
        return 0

    if args.cmd == "verify-baseline":
        base = load_baseline(args.path)
        cur = collect_fingerprint()
        res = verify_against_baseline(base["componentHashes"], cur.component_hashes)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["allowed"] else 1

    if args.cmd == "ocr":
        res = run_ocr(args.image)
        print(json.dumps(res.to_dict(), ensure_ascii=False, indent=2))
        return 0 if res.ok else 1

    if args.cmd == "demo":
        api = SchedulerAPI(dry_run=True)
        path = generate_mouse_path((100, 100), (640, 360), api.recorder.get_kinematics(), steps=12, seed=42)
        typed = api.type_text("你好Login")
        rag = RAGIndex()
        kf = KeyframeExtractor()
        if args.image:
            ocr_res = run_ocr(args.image)
            dec = kf.evaluate(0, 0.15, ocr_res.text)
            if dec.is_keyframe:
                rag.add_keyframe(0, ocr_res.text, ocr_res.confidence, dec.reason)
        else:
            dec = kf.evaluate(0, 0.0, "主页 Home")
            rag.add_keyframe(0, "主页 Home", 0.95, dec.reason)
            dec2 = kf.evaluate(600, 0.15, "登录按钮Login")
            rag.add_keyframe(600, "登录按钮Login", 0.92, dec2.reason)
        hits = rag.search("登录按钮")
        print(json.dumps({
            "capabilities": PlatformBridge().probe_capabilities(),
            "bezier_sample_count": len(path),
            "bezier_end": path[-1],
            "wubi_type_plan": typed,
            "rag_hits_for_login": hits,
            "kinematics": api.get_kinematics(),
        }, ensure_ascii=False, indent=2))
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
