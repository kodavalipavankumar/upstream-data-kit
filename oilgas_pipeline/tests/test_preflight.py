from unittest import TestCase
from unittest.mock import patch
from ops.preflight import check, role_audit, WAREHOUSES, MARK
from ops.bootstrap import foundation
from ops.session import ROLES, SERVICES


class Meta:
    role = "ACCOUNTADMIN"
    user = '"TEST_USER"'

    def __init__(self):
        self.statements = []
        self.responses = {
            "show databases like 'OILGAS%'": [
                {"name": "OILGAS_" + s}
                for s in ("BRONZE", "SILVER", "GOLD_DEV", "GOLD_PROD")
            ],
        }
        for db in ["OILGAS_BRONZE", "OILGAS_GOLD_DEV", "OILGAS_GOLD_PROD"]:
            self.responses["show grants on database " + db] = [
                dict(privilege="OWNERSHIP", grantee_name="ACCOUNTADMIN")
            ]
            self.responses["show schemas in database " + db] = [
                dict(name=s) for s in ["PUBLIC", "INFORMATION_SCHEMA", "MART"]
            ]

    def rows(self, sql):
        if not sql.lower().startswith("show "):
            raise AssertionError(sql)
        return self.responses.get(sql, [])

    def sql(self, sql, label=None):
        self.statements.append(sql.strip().upper())


class Guardrails(TestCase):
    def test_collision_guards(self):
        for cmd, row in [
            ("show users like 'OILGAS%'", dict(name="OILGAS_VALIDATOR_SVC")),
            ("show roles like 'OILGAS%'", dict(name="OILGAS_DEV_CI")),
            ("show grants to role PUBLIC", dict(name="OILGAS_GOLD_DEV")),
            ("show future grants in database OILGAS_GOLD_PROD", dict(name="other")),
            ("show warehouses", dict(name="OILGAS_DEV_INDEX_WH")),
            ("show resource monitors", dict(name="OILGAS_V3_LIMIT")),
            ("show schemas in database OILGAS_GOLD_PROD", dict(name="AI_R0001")),
            (
                "show grants on database OILGAS_BRONZE",
                dict(privilege="USAGE", grantee_name="OTHER"),
            ),
        ]:
            meta = Meta()
            meta.responses[cmd] = [row]
            with self.subTest(cmd=cmd), self.assertRaises(PermissionError):
                foundation(meta)
            self.assertFalse(meta.statements)

    def test_ddl_is_scoped(self):
        meta = Meta()
        self.assertEqual(check(meta)["managed_users"], 0)
        with patch("builtins.print"):
            foundation(meta)
        ddl = meta.statements
        self.assertEqual(sum(x.startswith("CREATE ROLE ") for x in ddl), len(ROLES))
        self.assertEqual(sum(x.startswith("CREATE USER ") for x in ddl), len(SERVICES))
        self.assertEqual(
            sum(x.startswith("CREATE WAREHOUSE ") for x in ddl), len(WAREHOUSES)
        )
        for s in ddl:
            self.assertNotIn(" OR REPLACE ", s)
            self.assertNotIn(" TO ROLE PUBLIC", s)
            self.assertNotIn("OILGAS_BRONZE", s)
            self.assertNotIn("TO ROLE OILGAS_PROD_DEPLOY", s)
            self.assertNotIn("TO ROLE OILGAS_DEV_CI", s)
            self.assertNotIn("ALTER ACCOUNT", s)
            self.assertFalse(s.startswith(("DROP ", "INSERT ", "DELETE ", "UPDATE ")))
            if s.startswith("CREATE WAREHOUSE"):
                for word in (
                    "INITIALLY_SUSPENDED=TRUE",
                    "AUTO_RESUME=FALSE",
                    MARK.upper(),
                ):
                    self.assertIn(word, s)
            if s.startswith("CREATE USER"):
                self.assertIn("DISABLED=TRUE", s)
                self.assertIn("DEFAULT_SECONDARY_ROLES=()", s)

    def test_isolated_restore(self):
        from tempfile import TemporaryDirectory
        from pathlib import Path
        import json
        from ai.release.snapshot import sha
        from ops.preflight import restored_bronze

        m = Meta()
        dbs = m.responses["show databases like 'OILGAS%'"]
        dbs.remove({"name": "OILGAS_SILVER"})
        for env in ("DEV", "PROD"):
            db = "OILGAS_SILVER_" + env
            dbs.append({"name": db})
            m.responses["show grants on database " + db] = [
                dict(privilege="OWNERSHIP", grantee_name="ACCOUNTADMIN")
            ]
            for layer in ("SILVER", "GOLD"):
                m.responses["show schemas in database OILGAS_" + layer + "_" + env] = [
                    dict(name=n) for n in ("INFORMATION_SCHEMA", "PUBLIC")
                ]
        self.assertEqual(check(m)["managed_roles"], 0)
        with TemporaryDirectory() as td, patch("ai.release.snapshot.OUTPUT", Path(td)):
            path = Path(td) / "snapshots" / "input.json"
            path.parent.mkdir()
            raw = json.dumps(dict(files={"D.T": {"rows": 7}}, excluded=[])).encode()
            path.write_bytes(raw)
            checksum = sha(path)
            path.with_name(checksum + ".json").write_bytes(raw)
            with self.assertRaises(PermissionError):
                restored_bronze(m, checksum)
            m.responses["show tables in database OILGAS_BRONZE"] = [
                dict(schema_name="D", name="T", rows=7)
            ]
            restored_bronze(m, checksum)
            m.responses["show schemas in database OILGAS_SILVER_PROD"].append(
                dict(name="UNKNOWN")
            )
            with self.assertRaises(PermissionError):
                check(m)

    def test_distinct_roles(self):
        m = Meta()
        m.responses["show roles like 'OILGAS%'"] = [
            {"name": "OILGAS_" + s} for s in ROLES
        ]
        for name in SERVICES:
            m.responses["show grants of role OILGAS_" + name] = [
                dict(granted_to="USER", grantee_name="OILGAS_" + name + "_SVC")
            ]
        self.assertEqual(role_audit(m), len(ROLES))
        right = dict(
            granted_on="ACCOUNT",
            name="account",
            privilege="USE AI FUNCTION AI_COMPLETE",
            grant_option="false",
        )
        consumer = "show grants to role OILGAS_PROD_CONSUMER"
        m.responses[consumer] = [right]
        self.assertEqual(role_audit(m), len(ROLES))
        for changed in [
            dict(right, privilege="USE AI FUNCTIONS"),
            dict(right, grant_option=True),
            dict(right, privilege="EXECUTE TASK"),
        ]:
            m.responses[consumer] = [changed]
            with self.assertRaises(PermissionError):
                role_audit(m)
        m.responses.pop(consumer)
        for suffix, kind, resource in [
            ("DEV_CI", "DATABASE", "OILGAS_GOLD_PROD"),
            ("PROD_DEPLOY", "ROLE", "OILGAS_PROD_PROMOTE"),
            ("PROD_DEPLOY", "TABLE", "OILGAS_OPS.CONTROL_PLANE.ACTIVE_RELEASE"),
        ]:
            cmd = "show grants to role OILGAS_" + suffix
            m.responses[cmd] = [dict(granted_on=kind, name=resource)]
            with self.assertRaises(PermissionError):
                role_audit(m)
            m.responses.pop(cmd)
