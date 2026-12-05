"""Preparing an observation copies registry identity, never historical telemetry."""
import importlib
import warnings
from contextlib import closing
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlsplit

import pytest


@pytest.fixture
def prefill_client(tmp_path, monkeypatch):
    monkeypatch.setenv("WP_FLEET_OPS_DB", str(tmp_path / "prefill.sqlite3"))
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient` is deprecated.*")
        from fastapi.testclient import TestClient
    import wp_fleet_ops.main as main

    importlib.reload(main)
    with TestClient(main.app) as client:
        yield client, main


class PrefillParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.inputs = {}
        self.links = []
        self.table_links = []
        self.forms = []
        self.buttons = []
        self.tags = []
        self.selects = []
        self.labels = []
        self.selection_urls = []
        self._in_selection_url = False
        self._select = None
        self._option = None
        self._button = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        self.tags.append(tag)
        if tag == "input" and "id" in attrs:
            self.inputs[attrs["id"]] = attrs
        elif tag == "a" and "observation-prefill-link" in (attrs.get("class") or "").split():
            self.links.append(attrs)
        elif tag == "a" and "table-observation-link" in (attrs.get("class") or "").split():
            self.table_links.append(attrs)
        elif tag == "form":
            self.forms.append(attrs)
        elif tag == "button":
            self._button = {"attrs": attrs, "form": self.forms[-1], "text": ""}
            self.buttons.append(self._button)
        elif tag == "select":
            self._select = {"attrs": attrs, "options": []}
            self.selects.append(self._select)
        elif tag == "option" and self._select is not None:
            self._option = {"attrs": attrs, "text": ""}
            self._select["options"].append(self._option)
        elif tag == "label":
            self.labels.append(attrs)
        elif tag == "p" and attrs.get("id") == "observation-selection-url":
            self._in_selection_url = True
            self.selection_urls.append("")

    def handle_data(self, data):
        if self._button is not None:
            self._button["text"] += data
        if self._option is not None:
            self._option["text"] += data
        if self._in_selection_url:
            self.selection_urls[-1] += data

    def handle_endtag(self, tag):
        if tag == "button":
            self._button = None
        elif tag == "option":
            self._option = None
        elif tag == "select":
            self._select = None
        elif tag == "p":
            self._in_selection_url = False


def parse(response):
    assert response.status_code == 200
    parser = PrefillParser()
    parser.feed(response.text)
    return parser


def evidence(main):
    return main.store.list_sites(), main.store.latest_dashboard(), main.store.latest_care_checks()


@pytest.mark.parametrize("account", ['Église & "Mission" <ops>', ""])
@pytest.mark.parametrize("observed", [False, True])
def test_prefill_uses_registered_identity_without_copying_observations(
    prefill_client, monkeypatch, account, observed,
):
    client, main = prefill_client
    name = '<img src=x onerror=alert(1)> Église & "Care"'
    url = 'https://prefill.example/path?a=1&b=%22review%22+plus'
    if observed:
        response = client.post("/snapshot", data={
            "name": name, "url": url, "client": account, "ssl_days": 4,
            "wp_updates": 8, "backup_age_hours": 96, "response_ms": 3000,
            "security_header_count": 1,
        }, follow_redirects=False)
        assert response.status_code == 303
    else:
        main.store.upsert_site(name, url, account)
    main.store.upsert_site("Other Site", "https://other-prefill.example", "Other Account")
    before = evidence(main)
    defaults = parse(client.get("/"))

    def unexpected_probe(*args, **kwargs):
        pytest.fail("Preparing a form must not contact the monitored site.")

    monkeypatch.setattr(main, "fetch_basic_site_check", unexpected_probe)
    # A query string cannot override the selected site's registry metadata.
    response = client.get("/", params={"site": url, "name": "Injected", "client": "Injected"})
    parser = parse(response)
    for prefix in ("care", "snapshot"):
        for field, expected in (("name", name), ("url", url), ("client", account)):
            control = parser.inputs[f"{prefix}-{field}"]
            assert control.get("value") == expected
            assert not {"disabled", "readonly", "autofocus"}.intersection(control)
    for key, attrs in defaults.inputs.items():
        if key not in {f"{prefix}-{field}" for prefix in ("care", "snapshot")
                       for field in ("name", "url", "client")}:
            assert parser.inputs[key] == attrs, "Historical telemetry must not become a new observation."
    assert parser.forms == defaults.forms
    assert "Forms prepared for" in response.text
    assert 'href="/#care-form"' in response.text
    assert name not in response.text and "img" not in parser.tags and "ops" not in parser.tags
    assert "Other Site" in response.text, "Prefill is not dashboard filtering or an authorization boundary."
    assert evidence(main) == before


def test_prefill_normalizes_a_known_site_and_reuses_inventory_reads(prefill_client, monkeypatch):
    client, main = prefill_client
    main.store.upsert_site("Known", "https://known-prefill.example/path", "Known Client")
    calls = {"report_evidence": 0, "_list_sites": 0, "_latest_dashboard": 0, "_latest_care_checks": 0}
    for method in calls:
        original = getattr(main.store, method)

        def counted(*args, _method=method, _original=original, **kwargs):
            calls[_method] += 1
            return _original(*args, **kwargs)

        monkeypatch.setattr(main.store, method, counted)
    parser = parse(client.get("/", params={"site": "HTTPS://KNOWN-PREFILL.EXAMPLE:443/path"}))
    assert parser.inputs["care-url"]["value"] == "https://known-prefill.example/path"
    assert calls == {method: 1 for method in calls}


@pytest.mark.parametrize("value, expected_status", [
    ("https://not-registered.example", 404), ("", 422),
    ("javascript:alert(1)", 422), ("https://bad_host.example", 422),
    ("https://prefill.example/" + "x" * 2048, 422),
])
def test_invalid_or_unknown_prefill_cannot_invent_registry_identity(prefill_client, value, expected_status):
    client, main = prefill_client
    before = evidence(main)
    response = client.get("/", params={"site": value})
    assert response.status_code == expected_status
    assert set(response.json()) == {"detail"}
    assert evidence(main) == before


@pytest.mark.parametrize("gap", ["registry_only", "snapshot", "care", "both"])
def test_monitoring_gap_shortcut_prepares_the_needed_observation(prefill_client, gap):
    client, main = prefill_client
    url = "https://gap-prefill.example/path?a=1&b=two+three"
    if gap == "registry_only":
        main.store.upsert_site("Gap Site", url, "Gap Account")
    else:
        response = client.post("/snapshot", data={
            "name": "Gap Site", "url": url, "client": "Gap Account", "uptime_ok": "true",
            "ssl_days": 90, "wp_updates": 0, "backup_age_hours": 12,
            "response_ms": 100, "security_header_count": 3,
        }, follow_redirects=False)
        assert response.status_code == 303
        with closing(main.store._connect()) as connection, connection:
            if gap in {"snapshot", "both"}:
                connection.execute("update snapshots set captured_at = '2000-01-01 00:00:00'")
            if gap in {"care", "both"}:
                connection.execute("update care_checks set checked_at = '2000-01-01 00:00:00'")
    before = evidence(main)
    parser = parse(client.get("/"))
    assert len(parser.links) == 1
    link = parser.links[0]
    target = urlsplit(link["href"])
    assert not target.scheme and not target.netloc
    assert target.path == "/"
    assert parse_qs(target.query, strict_parsing=True) == {"site": [url]}
    assert target.fragment == ("snapshot" if gap == "snapshot" else "care-form")
    assert link.get("aria-label") == f"Prepare observation for Gap Site ({url})"
    prepared = parse(client.get(link["href"]))
    assert prepared.inputs["care-name"]["value"] == "Gap Site"
    assert prepared.inputs["snapshot-client"]["value"] == "Gap Account"
    assert evidence(main) == before


def test_default_dashboard_keeps_empty_identity_fields_and_no_preparation_notice(prefill_client):
    client, _ = prefill_client
    response = client.get("/")
    parser = parse(response)
    assert parser.links == []
    assert parser.selection_urls == []
    assert "Forms prepared for" not in response.text
    for prefix in ("care", "snapshot"):
        for field in ("name", "url", "client"):
            assert not parser.inputs[f"{prefix}-{field}"].get("value")


def test_operator_can_submit_prepared_form_with_new_measurements(prefill_client):
    client, main = prefill_client
    main.store.upsert_site("Existing Site", "https://save-prefill.example", "Existing Client")
    parser = parse(client.get("/", params={"site": "https://save-prefill.example"}))
    payload = {attrs["name"]: attrs.get("value", "") for key, attrs in parser.inputs.items()
               if key.startswith("snapshot-")}
    payload.update(ssl_days="7", wp_updates="5", backup_age_hours="80", response_ms="2000")
    saved = client.post("/snapshot", data=payload, follow_redirects=False)
    assert saved.status_code == 303 and saved.headers["location"] == "/"
    assert main.store.health_counts() == {"sites": 1, "care_checks": 1, "fleet_snapshots": 1}
    row = main.store.latest_dashboard()[0]
    assert (row["name"], row["url"], row["client"]) == (
        "Existing Site", "https://save-prefill.example", "Existing Client",
    )
    assert (row["ssl_days"], row["wp_updates"], row["backup_age_hours"], row["response_ms"]) == (7, 5, 80, 2000)


@pytest.mark.parametrize("observed", [False, True])
def test_site_picker_prepares_any_registered_site_without_refreshing_evidence(
    prefill_client, monkeypatch, observed,
):
    client, main = prefill_client
    name = '<img src=x onerror=alert(1)> Église & "Care"'
    account = 'Mission & "Partners" <ops>'
    url = 'https://picker.example/path?a=1&b=%22review%22+plus'
    if observed:
        response = client.post("/snapshot", data={
            "name": name, "url": url, "client": account, "uptime_ok": "true",
            "ssl_days": 90, "wp_updates": 0, "backup_age_hours": 12,
            "response_ms": 100, "security_header_count": 3,
        }, follow_redirects=False)
        assert response.status_code == 303
    else:
        main.store.upsert_site(name, url, account)
    # Same-name sites must be distinguishable by URL and account.
    main.store.upsert_site(name, "https://other-picker.example", "")
    before = evidence(main)

    def unexpected_probe(*args, **kwargs):
        pytest.fail("Choosing a registered site must not run a network check.")

    monkeypatch.setattr(main, "fetch_basic_site_check", unexpected_probe)
    response = client.get("/")
    parser = parse(response)
    forms = [form for form in parser.forms if form.get("id") == "observation-picker-form"]
    assert len(forms) == 1
    form = forms[0]
    assert form["method"] == "get" and form["action"] == "/#care-form"
    assert form["aria-labelledby"] == "observation-picker-heading"
    assert '<h3 id="observation-picker-heading">Prepare observation</h3>' in response.text
    selects = [item for item in parser.selects if item["attrs"].get("id") == "observation-picker-site"]
    assert len(selects) == 1
    selector = selects[0]
    assert selector["attrs"]["name"] == "site" and "required" in selector["attrs"]
    assert {"for": "observation-picker-site"} in parser.labels
    assert selector["options"][0]["attrs"]["value"] == ""
    options = selector["options"][1:]
    assert [option["attrs"]["value"] for option in options] == [site["url"] for site in before[0]]
    assert [option["text"] for option in options] == [
        f"{site['name']} · {site['client'] or 'Unassigned'} · {site['url']}" for site in before[0]
    ]
    assert not any("selected" in option["attrs"] for option in options)
    assert "img" not in parser.tags and "ops" not in parser.tags
    prepared = parse(client.get("/", params={selector["attrs"]["name"]: url}))
    assert prepared.inputs["care-name"]["value"] == name
    assert prepared.inputs["snapshot-client"]["value"] == account
    selected = next(item for item in prepared.selects
                    if item["attrs"].get("id") == "observation-picker-site")
    assert [option["attrs"]["value"] for option in selected["options"]
            if "selected" in option["attrs"]] == [url]
    assert evidence(main) == before


def test_empty_registry_omits_observation_picker(prefill_client):
    client, _ = prefill_client
    parser = parse(client.get("/"))
    assert not any(form.get("id") == "observation-picker-form" for form in parser.forms)
    assert not any(item["attrs"].get("id") == "observation-picker-site" for item in parser.selects)


@pytest.mark.parametrize("observed", [False, True])
@pytest.mark.parametrize("label, fragment", [
    ("Prepare care check", "care-form"), ("Prepare fleet snapshot", "snapshot"),
])
def test_site_picker_offers_read_only_preparation_for_either_form(
    prefill_client, monkeypatch, observed, label, fragment,
):
    client, main = prefill_client
    url = 'https://picker-destination.example/path?a=1&b=%22review%22+plus'
    name, account = '<ops> Église & "Care"', 'Mission & "Partners"'
    if observed:
        saved = client.post("/snapshot", data={
            "name": name, "url": url, "client": account, "uptime_ok": "true",
            "ssl_days": 4, "wp_updates": 8, "backup_age_hours": 96,
            "response_ms": 3000, "security_header_count": 1,
        }, follow_redirects=False)
        assert saved.status_code == 303
    else:
        main.store.upsert_site(name, url, account)
    before = evidence(main)

    def unexpected_probe(*args, **kwargs):
        pytest.fail("Preparing either form must not contact the monitored site.")

    monkeypatch.setattr(main, "fetch_basic_site_check", unexpected_probe)
    defaults = parse(client.get("/"))
    buttons = [button for button in defaults.buttons
               if button["form"].get("id") == "observation-picker-form"]
    assert [button["text"] for button in buttons] == ["Prepare care check", "Prepare fleet snapshot"]
    button = next(button for button in buttons if button["text"] == label)
    attrs, form = button["attrs"], button["form"]
    assert attrs.get("type") == "submit"
    assert not {"name", "formnovalidate", "formtarget"}.intersection(attrs)
    assert attrs.get("formmethod", form["method"]) == "get"
    target = urlsplit(attrs.get("formaction", form["action"]))
    assert not target.scheme and not target.netloc and not target.query
    assert target.path == "/" and target.fragment == fragment
    assert defaults.inputs["care-updates"]["value"] == "0"
    assert defaults.inputs["snapshot-updates"]["value"] == "0"
    response = client.get(target.geturl(), params={"site": url})
    prepared = parse(response)
    for prefix in ("care", "snapshot"):
        for field, expected in (("name", name), ("url", url), ("client", account)):
            assert prepared.inputs[f"{prefix}-{field}"]["value"] == expected
    identity_ids = {f"{prefix}-{field}" for prefix in ("care", "snapshot")
                    for field in ("name", "url", "client")}
    for identifier, control in defaults.inputs.items():
        if identifier not in identity_ids:
            assert prepared.inputs[identifier] == control
    assert "ops" not in prepared.tags and "script" not in prepared.tags
    assert evidence(main) == before


@pytest.mark.parametrize("historical_source", [None, "snapshot", "care"])
def test_table_shortcuts_prepare_matching_forms_without_refreshing_evidence(
    prefill_client, monkeypatch, historical_source,
):
    client, main = prefill_client
    name = '<img src=x onerror=alert(1)> Église & "Care"'
    account = 'Mission & "Partners" <ops>'
    urls = [
        'https://table-prefill.example/path?a=1&b=%22review%22+plus',
        'https://other-table-prefill.example',
    ]
    for url in urls:
        saved = client.post("/snapshot", data={
            "name": name, "url": url, "client": account, "uptime_ok": "true",
            "ssl_days": 4, "wp_updates": 8, "backup_age_hours": 96,
            "response_ms": 3000, "security_header_count": 1,
        }, follow_redirects=False)
        assert saved.status_code == 303
    if historical_source:
        table, field = (
            ("snapshots", "captured_at") if historical_source == "snapshot"
            else ("care_checks", "checked_at")
        )
        with closing(main.store._connect()) as connection, connection:
            connection.execute(f"update {table} set {field} = '2000-01-01 00:00:00'")
    before = evidence(main)

    def unexpected_probe(*args, **kwargs):
        pytest.fail("A table shortcut must not contact the monitored site.")

    monkeypatch.setattr(main, "fetch_basic_site_check", unexpected_probe)
    defaults = parse(client.get("/"))
    assert len(defaults.table_links) == 4
    for index, fragment in enumerate(("snapshot", "care-form")):
        links = defaults.table_links[index * 2:(index + 1) * 2]
        assert {parse_qs(urlsplit(link["href"]).query)["site"][0] for link in links} == set(urls)
        for link in links:
            target = urlsplit(link["href"])
            assert not target.scheme and not target.netloc and target.path == "/"
            assert target.fragment == fragment
            query = parse_qs(target.query, strict_parsing=True)
            assert set(query) == {"site"} and len(query["site"]) == 1
            label = "fleet snapshot" if fragment == "snapshot" else "care check"
            assert link.get("aria-label") == f"Prepare {label} for {name} ({query['site'][0]})"
            assert "target" not in link and "download" not in link
            prepared = parse(client.get(link["href"]))
            for prefix in ("care", "snapshot"):
                for field, expected in (("name", name), ("url", query["site"][0]), ("client", account)):
                    assert prepared.inputs[f"{prefix}-{field}"]["value"] == expected
            for key, attrs in defaults.inputs.items():
                if key not in {f"{prefix}-{field}" for prefix in ("care", "snapshot")
                               for field in ("name", "url", "client")}:
                    assert prepared.inputs[key] == attrs
            assert "img" not in prepared.tags and "ops" not in prepared.tags
    assert evidence(main) == before


def test_empty_observation_tables_have_no_preparation_shortcuts(prefill_client):
    client, main = prefill_client
    assert parse(client.get("/")).table_links == []
    main.store.upsert_site("Registry only", "https://registry-table.example", "")
    assert parse(client.get("/")).table_links == []


@pytest.mark.parametrize("account", ['Église & "Mission" <ops>', ""])
@pytest.mark.parametrize("observed", [False, True])
def test_prepared_site_selects_its_client_report_without_changing_evidence(
    prefill_client, monkeypatch, account, observed,
):
    client, main = prefill_client
    url = "https://report-prefill.example"
    main.store.upsert_site("First account", "https://first-report.example", "A different client")
    if observed:
        saved = client.post("/snapshot", data={
            "name": "Prepared site", "url": url, "client": account,
            "uptime_ok": "true", "ssl_days": 90, "wp_updates": 0,
            "backup_age_hours": 12, "response_ms": 100, "security_header_count": 3,
        }, follow_redirects=False)
        assert saved.status_code == 303
    else:
        main.store.upsert_site("Prepared site", url, account)
    before = evidence(main)

    def unexpected_probe(*args, **kwargs):
        pytest.fail("Preparing a client report must not contact the monitored site.")

    monkeypatch.setattr(main, "fetch_basic_site_check", unexpected_probe)
    response = client.get("/", params={"site": url, "client": "A different client"})
    parser = parse(response)
    selector = next(item for item in parser.selects
                    if item["attrs"].get("id") == "client-report-account")
    selected = [option for option in selector["options"] if "selected" in option["attrs"]]
    assert len(selected) == 1
    assert selected[0]["attrs"]["value"] == (account or "Unassigned")
    assert selected[0]["text"] == (account or "Unassigned")
    assert selector["options"][0]["attrs"]["value"] == "A different client"
    form = next(form for form in parser.forms if form.get("id") == "client-report-form")
    assert form["method"] == "get" and form["action"] == "/report"
    assert "disabled" not in selector["attrs"]
    report = client.get(form["action"], params={selector["attrs"]["name"]: selected[0]["attrs"]["value"]})
    assert report.status_code == 200
    assert "Prepared site" in report.text and "First account" not in report.text
    assert "ops" not in parser.tags
    assert evidence(main) == before


def test_unprepared_dashboard_keeps_client_report_default_and_editable_accounts(prefill_client):
    client, main = prefill_client
    main.store.upsert_site("Second", "https://second-report.example", "Zeta account")
    main.store.upsert_site("First", "https://first-report.example", "Alpha account")
    selector = next(item for item in parse(client.get("/")).selects
                    if item["attrs"].get("id") == "client-report-account")
    assert [option["attrs"]["value"] for option in selector["options"]] == [
        "Alpha account", "Zeta account",
    ]
    assert not any("selected" in option["attrs"] for option in selector["options"])
    assert "disabled" not in selector["attrs"]


@pytest.mark.parametrize("account", ['Église & "Mission" <ops>', ""])
@pytest.mark.parametrize("historical", [False, True])
def test_same_name_gap_shortcuts_and_confirmation_identify_the_exact_site(
    prefill_client, monkeypatch, account, historical,
):
    from markupsafe import escape

    client, main = prefill_client
    name = '<img src=x onerror=alert(1)> Église & "Care"'
    urls = [
        'https://same-name.example/path?a=1&b=%22review%22+plus',
        'https://same-name.example/other?a=%3Cscript%3E&b=2',
    ]
    for url in urls:
        if historical:
            saved = client.post("/snapshot", data={
                "name": name, "url": url, "client": account,
                "uptime_ok": "true", "ssl_days": 90, "wp_updates": 0,
                "backup_age_hours": 12, "response_ms": 100, "security_header_count": 3,
            }, follow_redirects=False)
            assert saved.status_code == 303
        else:
            main.store.upsert_site(name, url, account)
    if historical:
        with closing(main.store._connect()) as connection, connection:
            connection.execute("update snapshots set captured_at = '2000-01-01 00:00:00'")
            connection.execute("update care_checks set checked_at = '2000-01-01 00:00:00'")
    before = evidence(main)

    def unexpected_probe(*args, **kwargs):
        pytest.fail("Disambiguating a prepared site must not run network checks.")

    monkeypatch.setattr(main, "fetch_basic_site_check", unexpected_probe)
    defaults = parse(client.get("/"))
    assert defaults.selection_urls == []
    assert len(defaults.links) == 2
    assert len({link.get("aria-label") for link in defaults.links}) == 2
    for link in defaults.links:
        target = urlsplit(link["href"])
        assert not target.scheme and not target.netloc and target.path == "/"
        query = parse_qs(target.query, strict_parsing=True)
        assert set(query) == {"site"} and len(query["site"]) == 1
        url = query["site"][0]
        assert url in urls
        assert link["aria-label"] == f"Prepare observation for {name} ({url})"
        response = client.get(link["href"])
        prepared = parse(response)
        assert prepared.selection_urls == [url]
        assert f'id="observation-selection-url" style="overflow-wrap:anywhere">{escape(url)}</p>' in response.text
        assert name not in response.text
        assert not {"img", "ops", "script"}.intersection(prepared.tags)
        for prefix in ("care", "snapshot"):
            assert prepared.inputs[f"{prefix}-url"]["value"] == url
            assert prepared.inputs[f"{prefix}-name"]["value"] == name
            assert prepared.inputs[f"{prefix}-client"]["value"] == account
    assert evidence(main) == before
