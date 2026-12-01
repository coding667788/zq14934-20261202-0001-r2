# -*- coding: utf-8 -*-
"""catalog.py 的单元测试。

覆盖 PROMPT 要求：
1. 两层 5 声明的完整展开对照（黄金断言）；
2. 缩短保留期被拒（同路径覆盖 + 祖先下限两种）；
3. 跨层别名折叠（可按完整路径消歧则放行，折叠成同一外部路径则拦截）；
4. 合法的等名覆盖（延长保留期 + 加严显示条件 + 别名替换/继承）；
另含上限校验、祖先隐藏、快照撤销与 check_manifest 复算/篡改检测。
"""
import copy
import unittest

from catalog import (
    Catalog, FieldDecl, decl,
    CatalogError, StructureError, LimitExceededError,
    RetentionShortenedError, DisplayLoosenedError, TemplateRevokedError,
    manifest_to_json, manifest_from_json,
)


def build_control():
    """两层、5 声明的对照系统。

    T0（父合同）: party / party.tax.code
    T1（子模板）: 覆盖 party.tax.code，新增 party.address / party.address.zip
    """
    c = Catalog(["r1", "r2"])
    c.add_template("T0", [
        decl("party", 3, ["r1", "r2"], alias="partner"),
        decl("party.tax.code", 7, ["r1"], alias="vat"),
    ])
    c.add_template("T1", [
        decl("party.tax.code", 10, ["r1"]),          # 合法等名覆盖：7 -> 10
        decl("party.address", 5, ["r1", "r2"]),      # 无别名
        decl("party.address.zip", 5, ["r1"], alias="postcode"),
    ], parent="T0")
    return c


class TestControlFullExpansion(unittest.TestCase):
    def setUp(self):
        self.c = build_control()

    def test_merged_fields_and_sources(self):
        merged, ids = self.c.effective_fields()
        self.assertEqual(ids, ["T0", "T1"])
        self.assertEqual(len(merged), 4)

        code = merged[("party", "tax", "code")]
        self.assertEqual(code.retention, 10)
        self.assertEqual(code.readers, frozenset({"r1"}))
        self.assertEqual(code.alias, "vat")          # 覆盖声明未带别名，沿用父别名
        self.assertEqual(code.retention_source, "T1")
        self.assertEqual(code.alias_source, "T0")
        self.assertEqual(code.declared_by, ["T0", "T1"])

        party = merged[("party",)]
        self.assertEqual((party.retention, party.retention_source), (3, "T0"))

    def test_resolve_r1_full_expansion(self):
        view = self.c.resolve("r1")
        self.assertEqual(view["visible_paths"], [
            "party", "party.address", "party.address.zip", "party.tax.code",
        ])
        self.assertEqual(view["projections"], [
            {"path": "party", "external": "partner", "alias": "partner"},
            {"path": "party.address", "external": "partner.address", "alias": None},
            {"path": "party.address.zip",
             "external": "partner.address.postcode", "alias": "postcode"},
            {"path": "party.tax.code", "external": "partner.tax.vat", "alias": "vat"},
        ])
        self.assertEqual(view["blocked"], [])

    def test_resolve_r2_condition_blocked(self):
        view = self.c.resolve("r2")
        self.assertEqual(view["visible_paths"], ["party", "party.address"])
        self.assertEqual(
            [(p["path"], p["external"]) for p in view["projections"]],
            [("party", "partner"), ("party.address", "partner.address")],
        )
        self.assertEqual(
            [(b["path"], b["reason"]) for b in view["blocked"]],
            [("party.address.zip", "condition"),
             ("party.tax.code", "condition")],
        )

    def test_audit_retention_sources(self):
        audit = self.c.audit()
        by_path = {e["path"]: e for e in audit["retention_sources"]}
        self.assertEqual(by_path["party"]["floor"], 0)
        self.assertIsNone(by_path["party"]["floor_source"])
        self.assertEqual(by_path["party"]["effective_retention"], 3)

        self.assertEqual(by_path["party.tax.code"]["floor"], 3)
        self.assertEqual(by_path["party.tax.code"]["floor_source"], "T0")
        self.assertEqual(by_path["party.tax.code"]["retention"], 10)
        self.assertEqual(by_path["party.tax.code"]["source"], "T1")
        self.assertEqual(by_path["party.tax.code"]["effective_retention"], 10)

        self.assertEqual(by_path["party.address"]["floor"], 3)
        self.assertEqual(by_path["party.address"]["floor_source"], "T0")
        self.assertEqual(by_path["party.address"]["effective_retention"], 5)

        # zip 的下限由直接祖先 address（5）决定，而非根 party（3）
        self.assertEqual(by_path["party.address.zip"]["floor"], 5)
        self.assertEqual(by_path["party.address.zip"]["floor_source"], "T1")
        self.assertEqual(by_path["party.address.zip"]["declared_by"], ["T1"])

        blocked = audit["blocked"]
        self.assertEqual(len(blocked), 2)
        self.assertTrue(all(b["reader"] == "r2" for b in blocked))
        self.assertTrue(all(b["reason"] == "condition" for b in blocked))


class TestRetentionShortenedRejected(unittest.TestCase):
    def test_same_path_override_shorten_rejected(self):
        c = Catalog(["r1"])
        c.add_template("T0", [decl("a", 5, ["r1"]), decl("a.b", 10, ["r1"])])
        with self.assertRaises(RetentionShortenedError) as cm:
            c.add_template("T1", [decl("a.b", 9, ["r1"])], parent="T0")
        self.assertIn("短于下限 10", str(cm.exception))
        self.assertIn("T0", str(cm.exception))
        self.assertNotIn("T1", c.templates)          # 整笔拒收，登记册不变

    def test_ancestor_floor_shorten_rejected(self):
        c = Catalog(["r1"])
        c.add_template("T0", [decl("a", 8, ["r1"])])
        with self.assertRaises(RetentionShortenedError):
            c.add_template("T1", [decl("a.b", 7, ["r1"])], parent="T0")

    def test_longer_retention_accepted(self):
        c = Catalog(["r1"])
        c.add_template("T0", [decl("a", 5, ["r1"]), decl("a.b", 10, ["r1"])])
        c.add_template("T1", [decl("a.b", 11, ["r1"])], parent="T0")
        self.assertEqual(
            c.effective_fields()[0][("a", "b")].retention, 11)


class TestAliasFolding(unittest.TestCase):
    def test_same_alias_disambiguated_by_full_path(self):
        # 同别名 y 挂在不同具体路径下，完整外部路径仍可消歧 -> 正常生成投影
        c = Catalog(["r1"])
        c.add_template("T0", [decl("a", 5, ["r1"]), decl("b", 5, ["r1"])])
        c.add_template("T1", [
            decl("a.c", 5, ["r1"], alias="y"),
            decl("b.c", 5, ["r1"], alias="y"),
        ], parent="T0")
        view = c.resolve("r1")
        self.assertEqual(
            sorted(p["external"] for p in view["projections"]),
            ["a", "a.y", "b", "b.y"],
        )
        self.assertEqual(view["blocked"], [])

    def test_cross_layer_fold_collision_blocked(self):
        # a 与 b 同别名 x，其下 c 又同别名 y -> 外部路径 x 与 x.y 各自折叠冲突
        c = Catalog(["r1"])
        c.add_template("T0", [
            decl("a", 5, ["r1"], alias="x"),
            decl("b", 5, ["r1"], alias="x"),
        ])
        c.add_template("T1", [
            decl("a.c", 5, ["r1"], alias="y"),
            decl("b.c", 5, ["r1"], alias="y"),
        ], parent="T0")
        view = c.resolve("r1")
        self.assertEqual(view["visible_paths"], ["a", "a.c", "b", "b.c"])
        self.assertEqual(view["projections"], [])      # 折叠冲突，全部不生成投影
        self.assertEqual(len(view["blocked"]), 4)
        self.assertTrue(all(b["reason"] == "alias_collision" for b in view["blocked"]))
        detail = next(b["detail"] for b in view["blocked"] if b["path"] == "a")
        self.assertEqual(detail["external"], "x")
        self.assertEqual(detail["conflicts"], ["a", "b"])

        audit = c.audit()
        self.assertEqual(len(audit["blocked"]), 4)     # 内审列出被拦路径

    def test_only_visible_fields_feed_alias_build(self):
        # 不可见字段不参与别名构建，因此不与可见字段发生冲突
        c = Catalog(["r1", "r2"])
        c.add_template("T0", [
            decl("a", 5, ["r1", "r2"], alias="x"),
            decl("b", 5, ["r2"], alias="x"),           # 对 r1 不可见
        ])
        view = c.resolve("r1")
        self.assertEqual(
            [(p["path"], p["external"]) for p in view["projections"]],
            [("a", "x")],
        )


class TestSameNameOverride(unittest.TestCase):
    def test_legal_override_tightens_and_replaces_alias(self):
        c = Catalog(["r1", "r2"])
        c.add_template("T0", [
            decl("a", 3, ["r1", "r2"]),
            decl("a.b", 5, ["r1", "r2"], alias="old"),
        ])
        c.add_template("T1", [decl("a.b", 6, ["r1"], alias="new")], parent="T0")
        f = c.effective_fields()[0][("a", "b")]
        self.assertEqual(f.readers, frozenset({"r1"}))
        self.assertEqual(f.retention, 6)
        self.assertEqual(f.alias, "new")
        self.assertEqual(f.readers_source, "T1")
        self.assertEqual(f.alias_source, "T1")
        self.assertEqual(f.declared_by, ["T0", "T1"])
        self.assertEqual(
            [b["path"] for b in c.resolve("r2")["blocked"]], ["a.b"])

    def test_display_loosening_rejected(self):
        c = Catalog(["r1", "r2"])
        c.add_template("T0", [
            decl("a", 3, ["r1", "r2"]),
            decl("a.b", 5, ["r1", "r2"]),
        ])
        c.add_template("T1", [decl("a.b", 6, ["r1"])], parent="T0")
        with self.assertRaises(DisplayLoosenedError):
            c.add_template("T2", [decl("a.b", 7, ["r1", "r2"])], parent="T1")

    def test_alias_inherited_when_child_omits_it(self):
        c = Catalog(["r1"])
        c.add_template("T0", [
            decl("a", 3, ["r1"]),
            decl("a.b", 5, ["r1"], alias="k"),
        ])
        c.add_template("T1", [decl("a.b", 6, ["r1"])], parent="T0")
        f = c.effective_fields()[0][("a", "b")]
        self.assertEqual(f.alias, "k")
        self.assertEqual(f.alias_source, "T0")

    def test_ancestor_hidden_blocks_descendant(self):
        # T1 收紧 a 的显示条件，未动 a.b；a.b 对 r2 因祖先隐藏而被拦
        c = Catalog(["r1", "r2"])
        c.add_template("T0", [
            decl("a", 5, ["r1", "r2"]),
            decl("a.b", 5, ["r1", "r2"]),
        ])
        c.add_template("T1", [decl("a", 5, ["r1"])], parent="T0")
        r2 = c.resolve("r2")
        self.assertEqual(r2["visible_paths"], [])
        self.assertEqual(
            sorted((b["path"], b["reason"]) for b in r2["blocked"]),
            [("a", "condition"), ("a.b", "ancestor_hidden")],
        )
        detail = next(b["detail"] for b in r2["blocked"]
                      if b["path"] == "a.b")
        self.assertEqual(detail["blocked_ancestor"], "a")
        self.assertEqual(c.resolve("r1")["visible_paths"], ["a", "a.b"])


class TestSnapshotRevocationAndCheck(unittest.TestCase):
    def setUp(self):
        self.c = build_control()

    def test_revocation_only_affects_later_snapshots(self):
        m1 = self.c.snapshot("m1")
        self.assertEqual([t["tid"] for t in m1["chain"]], ["T0", "T1"])
        self.assertEqual(len(m1["chain"][1]["declarations"]), 3)

        self.c.revoke("T1")
        m2 = self.c.snapshot("m2")
        self.assertEqual([t["tid"] for t in m2["chain"]], ["T0"])  # 新快照不含 T1

        # 旧快照固化了链内容，复核仍然通过
        self.assertTrue(self.c.check_manifest(m1)["ok"])
        self.assertTrue(self.c.check_manifest(m2)["ok"])

        # 撤销节点上不能再挂子模板
        with self.assertRaises(TemplateRevokedError):
            self.c.add_template("T2", [decl("x", 1, ["r1"])], parent="T1")

    def test_check_manifest_recomputes_views_and_audit(self):
        m = self.c.snapshot("m")
        result = self.c.check_manifest(m)
        self.assertTrue(result["ok"])
        self.assertTrue(result["digest_ok"])
        self.assertEqual(result["view_mismatches"], {})
        self.assertIsNone(result["audit_mismatches"])

        # JSON 往返后仍可复核
        self.assertTrue(self.c.check_manifest(manifest_from_json(manifest_to_json(m)))["ok"])

    def test_tampered_view_detected(self):
        m = self.c.snapshot("m")
        m["views"]["r1"]["projections"][0]["external"] = "TAMPERED"
        result = self.c.check_manifest(m)
        self.assertFalse(result["ok"])
        self.assertTrue(result["digest_ok"])             # 链未动，摘要仍对
        self.assertIn("r1", result["view_mismatches"])

    def test_tampered_digest_and_chain_detected(self):
        m = self.c.snapshot("m")
        m["digest"] = "0" * 64
        self.assertFalse(self.c.check_manifest(m)["ok"])

        m2 = self.c.snapshot("m2")
        m2["chain"][-1]["declarations"][0]["retention"] += 100  # 改链内容
        result = self.c.check_manifest(m2)
        self.assertFalse(result["digest_ok"])
        self.assertIsNotNone(result["audit_mismatches"])
        self.assertFalse(result["ok"])


class TestLimitsAndStructure(unittest.TestCase):
    def test_six_template_limit(self):
        c = Catalog(["r1"])
        c.add_template("T0", [decl("a", 1, ["r1"])])
        for i in range(1, 6):
            c.add_template(f"T{i}", [decl("a", 1, ["r1"])], parent=f"T{i-1}")
        self.assertEqual(len(c.templates), 6)
        with self.assertRaises(LimitExceededError):
            c.add_template("T6", [decl("a", 1, ["r1"])], parent="T5")

    def test_sixteen_declaration_limit(self):
        c = Catalog(["r1"])
        sixteen = [decl(f"a{i}", 1, ["r1"]) for i in range(16)]
        c.add_template("T0", sixteen)                    # 恰好 16 条，合法
        with self.assertRaises(LimitExceededError):
            c.add_template("T1", [decl("z", 1, ["r1"])], parent="T0")

    def test_four_reader_limit(self):
        Catalog(["r1", "r2", "r3", "r4"])                # 恰好 4 个，合法
        with self.assertRaises(LimitExceededError):
            Catalog(["r1", "r2", "r3", "r4", "r5"])

    def test_depth_limit(self):
        with self.assertRaises(StructureError):
            decl("a.b.c.d", 1, ["r1"])

    def test_top_level_nested_path_is_its_own_root(self):
        # 单模板内 a.b 无 a 声明：a 是本模板自身的根字段，合法
        c = Catalog(["r1"])
        c.add_template("T0", [decl("a.b", 1, ["r1"])])
        self.assertEqual(set(c.effective_fields()[0]), {("a", "b")})

    def test_cross_template_orphan_rejected(self):
        c = Catalog(["r1"])
        c.add_template("T0", [decl("x", 1, ["r1"])])
        with self.assertRaises(StructureError):
            # 父链与 T1 自身都没有根字段 a，无法沿确定路径下钻
            c.add_template("T1", [decl("a.b", 1, ["r1"])], parent="T0")

    def test_sparse_intermediate_structural_node_allowed(self):
        # a 已声明，中间分量 b 是纯结构节点（无声明字段），a.b.c 合法
        c = Catalog(["r1"])
        c.add_template("T0", [
            decl("a", 8, ["r1"]),
            decl("a.b.c", 9, ["r1"]),
        ])
        merged, _ = c.effective_fields()
        self.assertEqual(set(merged), {("a",), ("a", "b", "c")})
        entry = next(e for e in c.audit()["retention_sources"]
                     if e["path"] == "a.b.c")
        self.assertEqual(entry["floor"], 8)            # 下限来自声明祖先 a
        self.assertEqual(entry["floor_source"], "T0")
        view = c.resolve("r1")
        self.assertEqual(view["projections"][1]["external"], "a.b.c")

    def test_unknown_reader_rejected(self):
        c = Catalog(["r1"])
        with self.assertRaises(StructureError):
            c.add_template("T0", [decl("a", 1, ["r1", "ghost"])])

    def test_duplicate_path_in_same_template_rejected(self):
        c = Catalog(["r1"])
        with self.assertRaises(StructureError):
            c.add_template("T0", [
                decl("a", 1, ["r1"]), decl("a", 2, ["r1"])])

    def test_second_root_rejected(self):
        c = Catalog(["r1"])
        c.add_template("T0", [decl("a", 1, ["r1"])])
        with self.assertRaises(StructureError):
            c.add_template("T1", [decl("b", 1, ["r1"])])


if __name__ == "__main__":
    unittest.main(verbosity=2)
