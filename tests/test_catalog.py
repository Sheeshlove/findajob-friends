from app import ROOT
from app.catalog import build_run_config, hh_queries, load_catalog
from app.models import SearchPlan

CAT = load_catalog(ROOT / "catalog/sources.yaml")


def test_catalog_has_requested_sources():
    names = {c.name for s in CAT.spheres.values() for c in s.channels}
    assert {"hcareers_jobs", "careerwithh", "theblueprintcareer"} <= names   # Эйч и The Blueprint
    urls = " ".join(p.url for p in CAT.pages)
    assert "h.careers" in urls and "careerspace.app" in urls and "theblueprint.ru" in urls
    assert len(CAT.sphere_menu()) >= 20 and len(names) >= 150
    assert all(not s.startswith("uni_") for s, _ in CAT.sphere_menu()) and CAT.universities()


def test_run_config_merges_plans_without_duplicates(ctx):
    a = SearchPlan(roles=["Маркетолог"], hh_queries=["маркетолог OR SMM"], keywords=["маркетинг"],
                   spheres=["marketing", "start"], hh_area=2, remote_ok=True, experience=["noExperience"])
    b = SearchPlan(roles=["Юрист"], hh_queries=["юрист OR юрисконсульт", "маркетолог OR SMM"],
                   keywords=["юрист"], spheres=["legal"], hh_area=2, remote_ok=False,
                   experience=["between1And3"])
    cfg = build_run_config(ctx.cfg, CAT, [a, b])
    ch = cfg.telegram.channels
    assert "marketing_jobs" in ch and "legal_jobs" in ch and "hcareers_jobs" in ch and len(ch) == len(set(ch))
    assert "forallsales" not in ch                                   # чужая сфера не собирается
    assert "hcareers_jobs" in cfg.telegram.prefilter_channels and {"маркетинг", "юрист"} <= set(cfg.telegram.keywords)
    q = {(x.text, x.area, x.remote): x for x in cfg.hh_site.queries}
    assert len(q) == 3  # маркетолог СПб (общий) + маркетолог удалёнка + юрист СПб
    assert sorted(q[("маркетолог OR SMM", 2, False)].experience) == ["between1And3", "noExperience"]
    names = {p.name for p in cfg.career_pages}
    assert "Эйч — все вакансии" in names and "Эйч — для старта" in names and "getmatch" not in names
    assert ctx.cfg.telegram.channels == []                           # базовый конфиг не тронут
    assert "Юрист" in cfg.trudvsem.keywords


def test_hh_queries_remote_pass():
    p = SearchPlan(hh_queries=["дизайнер"], hh_area=1, remote_ok=True)
    assert [(q.area, q.remote) for q in hh_queries(p)] == [(1, False), (113, True)]
    p2 = SearchPlan(hh_queries=["дизайнер"], hh_area=113, remote_ok=True)
    assert len(hh_queries(p2)) == 1
