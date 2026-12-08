"""Testes do portão LICET, do risco por operação, das regras de política e do executor.

Sem rede: LICET (registro e integridade) e Meta são simulados.
"""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from performance_agency import config, executor, licet_gate, proposals  # noqa: E402
from performance_agency.meta import MetaClient, MetaError  # noqa: E402

HASH = "a" * 64
INTACT = lambda _cfg: {"status": "INTACT", "tampered": False, "records": 10}  # noqa: E731


def make_cfg(tmp: Path, **over):
    (tmp / "agencia").mkdir(parents=True, exist_ok=True)
    data = {"name": "Teste", "ad_account_id": "111", "page_id": "222", "dry_run": True,
            "limits": {"max_daily_budget_cents": 2000, "max_increase_pct": 20}}
    data.update(over)
    (tmp / "agencia" / "config.json").write_text(json.dumps(data), encoding="utf-8")
    return config.load(tmp)


def ledger_for(cfg, p, **over):
    rec = {"id": 7, "timestamp": time.time(), "authorized": True, "trust_level": "L1",
           "agent_id": cfg.agent_id, "action": p.licet_action(), "target": p.licet_target(cfg),
           "intent_hash": HASH, "ui_binding_status": "VERIFIED", "revoked": False}
    rec.update(over)
    return lambda _cfg, _h: rec


class FakeMeta(MetaClient):
    """Meta em 'modo real' sem rede: registra chamadas e devolve estado configurável."""

    def __init__(self, live=None):
        super().__init__("token-de-teste", dry_run=False)
        self.live = live or {}
        self.calls = []

    def _call(self, method, path, params):
        self.calls.append((method, path, params))
        if method == "GET":
            if path == "vid999" and path not in self.live:  # vídeo enviado no teste: já processado
                return {"status": {"video_status": "ready"}}
            return self.live.get(path, {})
        if path.endswith("/adimages"):
            return {"images": {"f": {"hash": "imghash"}}}
        return {"id": "999", "success": True}

    def _post_file(self, path, field_name, file_path, fields):
        self.calls.append(("UPLOAD", path, {"file": Path(file_path).name}))
        return {"id": "vid999"}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.cfg = make_cfg(self.tmp)
        self.p = proposals.create(self.cfg, "meta.adset.set_daily_budget",
                                  {"object_id": "333", "daily_budget_cents": 1800, "from_daily_budget_cents": 1500},
                                  "Orçamento 15 → 18", "teste", "voltar", 300, current_daily_cents=1500)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)
        os.environ.pop("AGENCY_DRY_RUN", None)

    def real_cfg(self, name="real"):
        os.environ["AGENCY_DRY_RUN"] = "0"
        return make_cfg(self.tmp / name, dry_run=False)


class GateTests(Base):
    def verify(self, **over):
        return licet_gate.verify(self.cfg, self.p, HASH, fetch=ledger_for(self.cfg, self.p, **over), integrity=INTACT)

    def test_valid_authorization_passes(self):
        r = self.verify()
        self.assertTrue(r.ok, r.reasons)

    def test_each_mismatch_is_refused(self):
        cases = {
            "authorized": False, "revoked": True, "agent_id": "outro-agente",
            "target": "meta:act_111:999", "action": "PA-x | outra coisa", "ui_binding_status": "ABSENT",
            "intent_hash": "b" * 64, "timestamp": time.time() - 3 * 3600,
        }
        for field, bad in cases.items():
            with self.subTest(field=field):
                self.assertFalse(self.verify(**{field: bad}).ok)

    def test_not_found_and_network_error_refuse(self):
        self.assertFalse(licet_gate.verify(self.cfg, self.p, HASH, fetch=lambda c, h: {}, integrity=INTACT).ok)

        def boom(*a):
            raise OSError("sem rede")
        self.assertFalse(licet_gate.verify(self.cfg, self.p, HASH, fetch=boom, integrity=INTACT).ok)

    def test_bad_hash_format_and_reuse(self):
        self.assertFalse(licet_gate.verify(self.cfg, self.p, "123", fetch=ledger_for(self.cfg, self.p), integrity=INTACT).ok)
        r = licet_gate.verify(self.cfg, self.p, HASH, used_hashes={HASH}, fetch=ledger_for(self.cfg, self.p), integrity=INTACT)
        self.assertFalse(r.ok)

    def test_tampered_or_unreachable_ledger_refuses(self):
        tampered = lambda c: {"status": "TAMPERED", "tampered": True, "tampered_at_id": 1}  # noqa: E731
        r = licet_gate.verify(self.cfg, self.p, HASH, fetch=ledger_for(self.cfg, self.p), integrity=tampered)
        self.assertFalse(r.ok)
        self.assertIn("não está íntegro", r.reasons[0])

        def boom(c):
            raise OSError("sem rede")
        self.assertFalse(licet_gate.verify(self.cfg, self.p, HASH, fetch=ledger_for(self.cfg, self.p), integrity=boom).ok)

    def test_trust_level_l0_only_in_simulation(self):
        self.assertTrue(self.verify(trust_level="L0").ok)  # simulação aceita simulador
        cfg = self.real_cfg()
        p = proposals.create(cfg, "meta.object.set_status", {"object_id": "1", "status": "ACTIVE"}, "Ativar 1", "x", "x")
        r = licet_gate.verify(cfg, p, HASH, fetch=ledger_for(cfg, p, trust_level="L0"), integrity=INTACT)
        self.assertFalse(r.ok)
        self.assertTrue(licet_gate.verify(cfg, p, HASH, fetch=ledger_for(cfg, p, trust_level="L1"), integrity=INTACT).ok)


class RiskTests(Base):
    def risk(self, op, params):
        return proposals.assess(op, params)[0]

    def test_classification(self):
        L, C = proposals.RISK_LICET, proposals.RISK_CONFIRM
        self.assertEqual(self.risk("meta.object.set_status", {"status": "ACTIVE"}), L)
        self.assertEqual(self.risk("meta.object.set_status", {"status": "PAUSED"}), C)
        self.assertEqual(self.risk("meta.adset.set_daily_budget", {"daily_budget_cents": 1800, "from_daily_budget_cents": 1500}), L)
        self.assertEqual(self.risk("meta.adset.set_daily_budget", {"daily_budget_cents": 1200, "from_daily_budget_cents": 1500}), C)
        self.assertEqual(self.risk("meta.adset.set_daily_budget", {"daily_budget_cents": 1200}), L)  # sem saber o atual
        self.assertEqual(self.risk("meta.launch.create_paused", {"daily_budget_cents": 1500}), C)

    def test_risk_in_file_is_never_trusted(self):
        path = self.cfg.proposals_dir / f"{self.p.id}.json"
        d = json.loads(path.read_text(encoding="utf-8"))
        d["risk"] = proposals.RISK_CONFIRM  # tentativa de rebaixar o risco no arquivo
        path.write_text(json.dumps(d), encoding="utf-8")
        self.assertEqual(proposals.load(self.cfg, self.p.id).risk, proposals.RISK_LICET)


class PolicyTests(Base):
    def test_budget_cap_and_scale_rule(self):
        with self.assertRaises(proposals.PolicyError):
            proposals.create(self.cfg, "meta.adset.set_daily_budget", {"object_id": "1", "daily_budget_cents": 2500},
                             "x", "x", "x", current_daily_cents=2000)
        with self.assertRaises(proposals.PolicyError):
            proposals.create(self.cfg, "meta.adset.set_daily_budget", {"object_id": "1", "daily_budget_cents": 2000},
                             "x", "x", "x", current_daily_cents=1500)

    def test_unknown_operation_and_missing_ids(self):
        with self.assertRaises(proposals.PolicyError):
            proposals.create(self.cfg, "meta.object.delete", {"object_id": "1"}, "x", "x", "x")
        cfg2 = make_cfg(self.tmp / "c2", ad_account_id="")
        with self.assertRaises(proposals.PolicyError):
            proposals.create(cfg2, "meta.object.set_status", {"object_id": "1", "status": "PAUSED"}, "x", "x", "x")

    def test_tampered_proposal_file_is_rejected(self):
        path = self.cfg.proposals_dir / f"{self.p.id}.json"
        d = json.loads(path.read_text(encoding="utf-8"))
        d["params"]["daily_budget_cents"] = 2000
        path.write_text(json.dumps(d), encoding="utf-8")
        with self.assertRaises(proposals.PolicyError):
            proposals.load(self.cfg, self.p.id)


class ExecutorTests(Base):
    def test_cannot_execute_without_authorization(self):
        with self.assertRaises(executor.ExecutionRefused):
            executor.execute(self.cfg, self.p.id, meta=MetaClient("", dry_run=True),
                             fetch=ledger_for(self.cfg, self.p), integrity=INTACT)

    def test_licet_approve_then_dry_run_execute(self):
        fetch = ledger_for(self.cfg, self.p)
        executor.approve(self.cfg, self.p.id, HASH, fetch=fetch, integrity=INTACT)
        p, result = executor.execute(self.cfg, self.p.id, meta=MetaClient("", dry_run=True), fetch=fetch, integrity=INTACT)
        self.assertTrue(result["dry_run"])
        self.assertEqual(result["params"]["daily_budget"], "1800")
        self.assertNotIn("access_token", json.dumps(result))
        self.assertEqual(p.status, "aprovada")

    def test_same_licet_hash_cannot_approve_two_proposals(self):
        executor.approve(self.cfg, self.p.id, HASH, fetch=ledger_for(self.cfg, self.p), integrity=INTACT)
        p2 = proposals.create(self.cfg, "meta.object.set_status", {"object_id": "333", "status": "PAUSED"},
                              "Pausar 333", "x", "x")
        with self.assertRaises(executor.ExecutionRefused):
            executor.approve(self.cfg, p2.id, HASH, fetch=ledger_for(self.cfg, p2), integrity=INTACT)

    def test_revoked_or_tampered_after_approval_blocks_execution(self):
        executor.approve(self.cfg, self.p.id, HASH, fetch=ledger_for(self.cfg, self.p), integrity=INTACT)
        with self.assertRaises(executor.ExecutionRefused):
            executor.execute(self.cfg, self.p.id, meta=MetaClient("", dry_run=True),
                             fetch=ledger_for(self.cfg, self.p, revoked=True), integrity=INTACT)
        with self.assertRaises(executor.ExecutionRefused):
            executor.execute(self.cfg, self.p.id, meta=MetaClient("", dry_run=True), fetch=ledger_for(self.cfg, self.p),
                             integrity=lambda c: {"status": "TAMPERED", "tampered": True})

    def test_confirmation_only_for_actions_that_do_not_release_spend(self):
        with self.assertRaises(executor.ExecutionRefused):  # aumento de gasto: confirmação não serve
            executor.confirm(self.cfg, self.p.id, f"CONFIRMO {self.p.id}", "Ana")
        pause = proposals.create(self.cfg, "meta.object.set_status", {"object_id": "333", "status": "PAUSED"},
                                 "Pausar 333", "custo alto", "reativar")
        with self.assertRaises(executor.ExecutionRefused):  # frase errada
            executor.confirm(self.cfg, pause.id, "confirmo", "Ana")
        executor.confirm(self.cfg, pause.id, f"CONFIRMO {pause.id}", "Ana")
        p, result = executor.execute(self.cfg, pause.id, meta=MetaClient("", dry_run=True), integrity=INTACT)
        self.assertEqual(result["params"]["status"], "PAUSED")

    def test_live_state_changed_requires_new_consultation(self):
        cfg = self.real_cfg()
        p = proposals.create(cfg, "meta.adset.set_daily_budget",
                             {"object_id": "333", "daily_budget_cents": 1200, "from_daily_budget_cents": 1500},
                             "Reduzir 15 → 12", "x", "x", current_daily_cents=1500)
        executor.confirm(cfg, p.id, f"CONFIRMO {p.id}", "Ana")
        meta = FakeMeta(live={"333": {"daily_budget": "1700"}})  # alguém mudou na Meta depois da proposta
        with self.assertRaises(executor.ExecutionRefused):
            executor.execute(cfg, p.id, meta=meta, integrity=INTACT)
        self.assertFalse([c for c in meta.calls if c[0] == "POST"])  # nada foi escrito

    def test_live_state_unchanged_executes_in_real_mode(self):
        cfg = self.real_cfg("real2")
        p = proposals.create(cfg, "meta.object.set_status", {"object_id": "444", "status": "PAUSED"},
                             "Pausar 444", "x", "x")
        executor.confirm(cfg, p.id, f"CONFIRMO {p.id}", "Ana")
        meta = FakeMeta(live={"444": {"status": "ACTIVE"}})
        p, _ = executor.execute(cfg, p.id, meta=meta, integrity=INTACT)
        self.assertEqual(p.status, "executada")
        self.assertIn(("POST", "444", {"status": "PAUSED"}), [(m, path, prm) for m, path, prm in meta.calls])

    def test_real_mode_needs_env_flag(self):
        cfg = make_cfg(self.tmp / "c3", dry_run=False)
        self.assertTrue(cfg.dry_run)


class HumanSpendApprovalTests(Base):
    """Enquanto o LICET não está ativo, o cliente pode escolher autorização humana digitada para gasto."""

    def test_default_still_requires_licet_for_spend(self):
        with self.assertRaises(executor.ExecutionRefused):
            executor.confirm(self.cfg, self.p.id, f"AUTORIZO GASTO {self.p.id}", "Christian")

    def test_human_mode_needs_exact_phrase_and_name(self):
        cfg = make_cfg(self.tmp / "h1", spend_approval="humano")
        p = proposals.create(cfg, "meta.object.set_status", {"object_id": "1", "status": "ACTIVE"}, "Ativar 1", "x", "x")
        with self.assertRaises(executor.ExecutionRefused):
            executor.confirm(cfg, p.id, f"CONFIRMO {p.id}", "Christian")  # frase de ação sem gasto não serve
        with self.assertRaises(executor.ExecutionRefused):
            executor.confirm(cfg, p.id, f"AUTORIZO GASTO {p.id}", "  ")  # sem nome
        executor.confirm(cfg, p.id, f"AUTORIZO GASTO {p.id}", "Christian")
        _, result = executor.execute(cfg, p.id, meta=MetaClient("", dry_run=True), integrity=INTACT)
        self.assertEqual(result["params"]["status"], "ACTIVE")

    def test_switching_back_to_licet_invalidates_typed_spend_approval(self):
        cfg = make_cfg(self.tmp / "h2", spend_approval="humano")
        p = proposals.create(cfg, "meta.object.set_status", {"object_id": "1", "status": "ACTIVE"}, "Ativar 1", "x", "x")
        executor.confirm(cfg, p.id, f"AUTORIZO GASTO {p.id}", "Christian")
        cfg_licet = make_cfg(self.tmp / "h2", spend_approval="licet")
        with self.assertRaises(executor.ExecutionRefused):
            executor.execute(cfg_licet, p.id, meta=MetaClient("", dry_run=True), integrity=INTACT)

    def test_invalid_mode_rejected(self):
        with self.assertRaises(ValueError):
            make_cfg(self.tmp / "h3", spend_approval="automatico")


class AdsTests(Base):
    def setUp(self):
        super().setUp()
        self.ad_cfg = make_cfg(self.tmp / "ads", instagram_user_id="777")
        (self.tmp / "ads" / "criativos").mkdir()
        for f in ("img.jpg", "vid.mp4", "capa.jpg"):
            (self.tmp / "ads" / "criativos" / f).write_bytes(f.encode() * 10)
        self.ads = [
            {"name": "A1 video", "type": "video", "file": "criativos/vid.mp4", "thumbnail": "criativos/capa.jpg",
             "primary_text": "One tree.", "headline": "Launch price", "welcome_message": "Hi!"},
            {"name": "A3 imagem", "type": "image", "file": "criativos/img.jpg",
             "primary_text": "Carved from one tree.", "headline": "$6,600"},
        ]

    def launch(self, cfg=None):
        cfg = cfg or self.ad_cfg
        return proposals.create(cfg, "meta.launch.create_paused", {
            "campaign_name": "C", "adset_name": "S", "daily_budget_cents": 1500,
            "targeting": {"geo_locations": {"countries": ["US"]}}, "ads": [dict(a) for a in self.ads]},
            "Lançar", "x", "x")

    def test_launch_with_ads_dry_run(self):
        p = self.launch()
        self.assertEqual(p.risk, proposals.RISK_CONFIRM)
        self.assertEqual(len(p.params["ads"][0]["file_sha256"]), 64)
        executor.confirm(self.ad_cfg, p.id, f"CONFIRMO {p.id}", "Ana")
        _, result = executor.execute(self.ad_cfg, p.id, meta=MetaClient("", dry_run=True), integrity=INTACT)
        self.assertEqual(len(result["ads"]), 2)
        story = json.loads(result["ads"][0]["creative"]["params"]["object_story_spec"])
        self.assertIn("video_data", story)
        feed = json.loads(result["ads"][0]["creative"]["params"]["asset_feed_spec"])
        self.assertEqual(feed["optimization_type"], "DOF_MESSAGING_DESTINATION")
        self.assertEqual(len(feed["call_to_actions"]), 3)

    def test_changed_file_after_authorization_is_refused(self):
        p = self.launch()
        executor.confirm(self.ad_cfg, p.id, f"CONFIRMO {p.id}", "Ana")
        (self.tmp / "ads" / "criativos" / "img.jpg").write_bytes(b"outra imagem")
        with self.assertRaises(executor.ExecutionRefused):
            executor.execute(self.ad_cfg, p.id, meta=MetaClient("", dry_run=True), integrity=INTACT)

    def test_missing_instagram_or_file_outside_folder(self):
        with self.assertRaises(proposals.PolicyError):
            self.launch(make_cfg(self.tmp / "ads", instagram_user_id=""))
        bad = [dict(self.ads[1], file="../fora.jpg")]
        with self.assertRaises(proposals.PolicyError):
            proposals.create(self.ad_cfg, "meta.ads.create", {"object_id": "5", "campaign_id": "4", "ads": bad},
                             "x", "x", "x")

    def test_new_ads_in_active_campaign_require_spend_approval(self):
        p = proposals.create(self.ad_cfg, "meta.ads.create",
                             {"object_id": "5", "campaign_id": "4", "ads": [dict(self.ads[1])]}, "Novos", "x", "x")
        self.assertEqual(p.risk, proposals.RISK_LICET)
        with self.assertRaises(executor.ExecutionRefused):
            executor.confirm(self.ad_cfg, p.id, f"CONFIRMO {p.id}", "Ana")

    def test_paused_expected_but_campaign_active_stops_in_real_mode(self):
        os.environ["AGENCY_DRY_RUN"] = "0"
        cfg = make_cfg(self.tmp / "ads", dry_run=False, instagram_user_id="777")
        p = proposals.create(cfg, "meta.ads.create", {"object_id": "5", "campaign_id": "4", "campaign_paused_expected": True,
                                                      "ads": [dict(self.ads[1])]}, "Novos", "x", "x")
        executor.confirm(cfg, p.id, f"CONFIRMO {p.id}", "Ana")
        meta = FakeMeta(live={"4": {"status": "ACTIVE"}})
        with self.assertRaises(executor.ExecutionRefused):
            executor.execute(cfg, p.id, meta=meta, integrity=INTACT)
        self.assertFalse([c for c in meta.calls if c[0] in ("POST", "UPLOAD")])

    def test_real_mode_launch_creates_everything(self):
        os.environ["AGENCY_DRY_RUN"] = "0"
        cfg = make_cfg(self.tmp / "ads", dry_run=False, instagram_user_id="777")
        p = self.launch(cfg)
        executor.confirm(cfg, p.id, f"CONFIRMO {p.id}", "Ana")
        meta = FakeMeta()
        p, result = executor.execute(cfg, p.id, meta=meta, integrity=INTACT)
        paths = [c[1] for c in meta.calls]
        self.assertEqual(p.status, "executada")
        self.assertEqual(sum(1 for x in paths if x.endswith("/ads")), 2)
        self.assertTrue(any(x.endswith("/advideos") for x in paths))


class ReportTests(Base):
    def test_report_from_api_flags_ads(self):
        from performance_agency import report
        meta = FakeMeta()
        meta.insights = lambda *a, **k: {"data": [
            {"ad_name": "A1 video", "adset_name": "DAL", "spend": "70", "frequency": "1.4",
             "actions": [{"action_type": "onsite_conversion.messaging_conversation_started_7d", "value": "0"}]},
            {"ad_name": "A3 imagem", "adset_name": "DAL", "spend": "40", "frequency": "3.1",
             "actions": [{"action_type": "onsite_conversion.messaging_conversation_started_7d", "value": "4"}]},
        ]}
        text = report.from_api(self.cfg, meta)
        self.assertIn("gastou 3× o alvo sem conversa", text)
        self.assertIn("frequência alta", text)
        self.assertIn("$110.00 gastos", text)

    def test_report_without_csv_says_missing(self):
        from performance_agency import report
        path = report.write(self.cfg)
        self.assertIn("MISSING", path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()


class ResumeLaunchTests(unittest.TestCase):
    """Retomada de lançamento: usa a campanha já criada (pausada) em vez de criar outra."""

    def _run(self, live_status):
        tmp = Path(tempfile.mkdtemp())
        cfg = make_cfg(tmp, spend_approval="humano")
        params = {"campaign_name": "C", "adset_name": "S", "daily_budget_cents": 1500,
                  "targeting": {"geo_locations": {"countries": ["US"]}}, "existing_campaign_id": "555"}
        p = proposals.create(cfg, "meta.launch.create_paused", params, "retomar", "teste", "")
        executor.confirm(cfg, p.id, f"CONFIRMO {p.id}", "Teste")
        meta = FakeMeta(live={"555": {"status": live_status}})
        return meta, executor.execute(cfg, p.id, meta=meta)

    def test_reuses_paused_campaign(self):
        meta, (p, result) = self._run("PAUSED")
        self.assertFalse(any(c[1].endswith("/campaigns") for c in meta.calls))
        adset_call = [c for c in meta.calls if c[1].endswith("/adsets")][0]
        self.assertEqual(adset_call[2]["campaign_id"], "555")
        self.assertTrue(result["campaign"]["reused"])

    def test_refuses_active_campaign(self):
        with self.assertRaises(executor.ExecutionRefused):
            self._run("ACTIVE")


class VideoReadyTests(unittest.TestCase):
    def test_waits_until_ready(self):
        states = iter(["processing", "processing", "ready"])
        meta = FakeMeta()
        meta.get = lambda obj, fields: {"status": {"video_status": next(states)}}
        slept = []
        meta.wait_video_ready("v1", every=1, sleep=slept.append)
        self.assertEqual(len(slept), 2)

    def test_gives_up_after_timeout(self):
        meta = FakeMeta()
        meta.get = lambda obj, fields: {"status": {"video_status": "processing"}}
        with self.assertRaises(MetaError):
            meta.wait_video_ready("v1", timeout=3, every=1, sleep=lambda s: None)


class AdsWhatsappFromAdsetTests(unittest.TestCase):
    def test_no_whatsapp_button_when_adset_has_no_whatsapp(self):
        tmp = Path(tempfile.mkdtemp())
        cfg = make_cfg(tmp, instagram_user_id="333")
        (tmp / "criativos").mkdir()
        (tmp / "criativos" / "a.jpg").write_bytes(b"img")
        params = {"object_id": "777", "campaign_id": "555", "campaign_paused_expected": True,
                  "ads": [{"name": "A", "type": "image", "file": "criativos/a.jpg", "headline": "h",
                           "primary_text": "t", "welcome_message": "w"}]}
        p = proposals.create(cfg, "meta.ads.create", params, "ads", "teste", "")
        executor.confirm(cfg, p.id, f"CONFIRMO {p.id}", "Teste")
        meta = FakeMeta(live={"555": {"status": "PAUSED"},
                              "777": {"destination_type": "MESSAGING_INSTAGRAM_DIRECT_MESSENGER"}})
        executor.execute(cfg, p.id, meta=meta)
        creative = [c for c in meta.calls if c[1].endswith("/adcreatives")][0][2]
        types = [c["type"] for c in json.loads(creative["asset_feed_spec"])["call_to_actions"]] \
            if isinstance(creative["asset_feed_spec"], str) else \
            [c["type"] for c in creative["asset_feed_spec"]["call_to_actions"]]
        self.assertNotIn("WHATSAPP_MESSAGE", types)


class InstagramTests(unittest.TestCase):
    """Publicação orgânica: arquivos presos por SHA-256, objetivo com chamada na legenda, conferência do
    arquivo público e publicação em contêineres."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.cfg = make_cfg(self.tmp, instagram_user_id="IG1", spend_approval="humano",
                            instagram_media_base_url="https://site.test/ig", instagram_media_dir="site/ig")
        (self.tmp / "criativos").mkdir()
        for n in ("a.jpg", "b.jpg"):
            (self.tmp / "criativos" / n).write_bytes(n.encode() * 50)

    def _spec(self, **over):
        params = {"kind": "carousel", "goal": "engajamento", "files": ["criativos/a.jpg", "criativos/b.jpg"],
                  "caption": "Which one is yours? Comment below 👇\nDM \"TABLE\" for price."}
        params.update(over)
        return params

    def _create(self, **over):
        return proposals.create(self.cfg, "instagram.publish", self._spec(**over), "post", "teste", "")

    def test_binds_files_and_public_urls(self):
        p = self._create()
        f = p.params["files"][0]
        self.assertEqual(len(f["sha256"]), 64)
        self.assertTrue(f["url"].startswith("https://site.test/ig/" + f["sha256"][:12]))
        self.assertEqual(p.risk, proposals.RISK_CONFIRM)

    def test_goal_requires_matching_call_to_action(self):
        with self.assertRaises(proposals.PolicyError):
            self._create(goal="seguidores", caption="Like it?\nBeautiful table. DM us.")
        self._create(goal="seguidores", caption="Want more?\nFollow for the next one. DM us.")
        with self.assertRaises(proposals.PolicyError):
            self._create(goal="vendas")

    def test_refuses_file_outside_client_folder_and_non_jpeg(self):
        outside = Path(tempfile.mkdtemp()) / "x.jpg"
        outside.write_bytes(b"x")
        with self.assertRaises(proposals.PolicyError):
            self._create(files=[str(outside), "criativos/a.jpg"])
        (self.tmp / "criativos" / "c.png").write_bytes(b"png")
        with self.assertRaises(proposals.PolicyError):
            self._create(files=["criativos/a.jpg", "criativos/c.png"])

    def _execute(self, p, download):
        executor.confirm(self.cfg, p.id, f"CONFIRMO {p.id}", "Teste")
        meta = FakeMeta(live={"IG1/content_publishing_limit": {"data": [{"quota_usage": 1, "config": {"quota_total": 100}}]},
                              "999": {"permalink": "https://instagram.com/p/x", "status_code": "FINISHED"},
                              "IG1": {"username": "rwt", "followers_count": 411, "media_count": 31}})
        return meta, executor.execute(self.cfg, p.id, meta=meta, download=download, sleep=lambda s: None)

    def test_carousel_publishes_children_then_parent(self):
        from performance_agency import instagram
        p = self._create()
        instagram.stage(self.cfg, p.params)
        files = {f["url"]: (self.tmp / f["file"]).read_bytes() for f in p.params["files"]}
        meta, (p2, result) = self._execute(p, lambda url: files[url])
        posts = [c for c in meta.calls if c[0] == "POST"]
        self.assertEqual([c[1] for c in posts], ["IG1/media", "IG1/media", "IG1/media", "IG1/media_publish"])
        self.assertEqual(posts[2][2]["media_type"], "CAROUSEL")
        self.assertEqual(p2.status, "executada")
        self.assertEqual(result["conta_no_momento"]["followers"], 411)
        self.assertTrue((self.tmp / "site" / "ig").exists())

    def test_ai_label_goes_on_parent_container_only(self):
        from performance_agency import instagram
        p = self._create(ai_generated=True)
        instagram.stage(self.cfg, p.params)
        files = {f["url"]: (self.tmp / f["file"]).read_bytes() for f in p.params["files"]}
        meta, (p2, _) = self._execute(p, lambda url: files[url])
        posts = [c for c in meta.calls if c[0] == "POST"]
        self.assertNotIn("is_ai_generated", posts[0][2])
        self.assertEqual(posts[2][2]["is_ai_generated"], "true")

    def test_files_from_ai_folder_require_ai_label(self):
        (self.tmp / "criativos" / "ia").mkdir()
        for n in ("x.jpg", "y.jpg"):
            (self.tmp / "criativos" / "ia" / n).write_bytes(n.encode() * 50)
        with self.assertRaises(proposals.PolicyError):
            self._create(files=["criativos/ia/x.jpg", "criativos/ia/y.jpg"])
        self._create(files=["criativos/ia/x.jpg", "criativos/ia/y.jpg"], ai_generated=True)

    def test_caption_must_open_with_question_and_convert(self):
        with self.assertRaises(proposals.PolicyError):
            self._create(caption="One solid trunk. Ten seats.\nComment below. DM us.")
        with self.assertRaises(proposals.PolicyError):
            self._create(caption="Which one is yours?\nComment below.")
        self._create(caption="Which one is yours? 👇\nComment below. DM \"TABLE\" for price.")

    def test_refuses_when_public_file_differs(self):
        p = self._create()
        with self.assertRaises(executor.ExecutionRefused):
            self._execute(p, lambda url: b"outra imagem")

    def test_refuses_when_local_file_changed(self):
        p = self._create()
        (self.tmp / "criativos" / "a.jpg").write_bytes(b"mudou")
        with self.assertRaises(executor.ExecutionRefused):
            self._execute(p, lambda url: b"")
