# -*- coding: utf-8 -*-
"""端到端演示：两层 5 声明的字段投影、内审与快照复核。

运行：python -I -B demo.py
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from catalog import Catalog, decl, manifest_to_json  # noqa: E402


def main() -> None:
    c = Catalog(["r1", "r2"])
    c.add_template("T0", [
        decl("party", 3, ["r1", "r2"], alias="partner"),
        decl("party.tax.code", 7, ["r1"], alias="vat"),
    ])
    c.add_template("T1", [
        decl("party.tax.code", 10, ["r1"]),          # 等名覆盖：7 -> 10
        decl("party.address", 5, ["r1", "r2"]),
        decl("party.address.zip", 5, ["r1"], alias="postcode"),
    ], parent="T0")

    print("== resolve(r1) ==")
    print(json.dumps(c.resolve("r1"), ensure_ascii=False, indent=2))
    print("\n== resolve(r2) ==")
    print(json.dumps(c.resolve("r2"), ensure_ascii=False, indent=2))
    print("\n== audit ==")
    print(json.dumps(c.audit(), ensure_ascii=False, indent=2))

    manifest = c.snapshot("demo-0001")
    print("\n== check_manifest（原始快照） ==")
    print(json.dumps(c.check_manifest(manifest), ensure_ascii=False, indent=2))

    c.revoke("T1")
    later = c.snapshot("demo-0002")
    print("\n== 撤销 T1 后新快照的链 ==")
    print([t["tid"] for t in later["chain"]])
    print("旧快照复核仍通过:", c.check_manifest(manifest)["ok"])
    print("\n== 快照 JSON 摘要（前 400 字符） ==")
    print(manifest_to_json(manifest)[:400], "...")


if __name__ == "__main__":
    main()
