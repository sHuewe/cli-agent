"""The API browser application is a packaged, standalone JavaScript resource."""
from importlib.resources import files
from cli_agent.interfaces.web_ui_api import API_APP_JS


def test_api_js_is_packaged_resource_without_transformation():
    source = files("cli_agent.interfaces").joinpath("static", "app.js").read_text(encoding="utf-8")
    assert source == API_APP_JS
    assert source.lstrip().startswith("(() => {")


def test_i18n_catalog_is_packaged_and_discovered_from_json():
    from cli_agent.interfaces.web_ui_api import API_I18N_JS
    from cli_agent.interfaces.web_ui import INDEX_HTML
    from cli_agent.interfaces.web_ui_locales import available_locales, get_locale

    source = files("cli_agent.interfaces").joinpath("static", "i18n.js").read_text(encoding="utf-8")
    assert source == API_I18N_JS
    assert '<script src="/assets/i18n.js" defer></script>' in INDEX_HTML
    assert INDEX_HTML.index("/assets/i18n.js") < INDEX_HTML.index("/assets/app.js")
    assert 'id="language-select"' in INDEX_HTML
    assert 'value="de"' not in INDEX_HTML  # Languages come from the manifest.
    assert "window.localStorage.setItem(STORAGE_KEY, locale)" in source
    assert "document.documentElement.lang = locale" in source
    assert "locales.json" in source
    assert "new Option(displayName(code), code)" in source
    assert "ready: initialize()" in source
    assert "const messages = Object.freeze({" not in source  # No embedded translation catalog.
    assert {"en", "de"}.issubset(available_locales())
    english, german = get_locale("en"), get_locale("de")
    assert english and german
    assert english.keys() == german.keys()
    assert len(english) >= 70
    assert english["session.new"] == "New session in new tab"
    assert german["session.new"] == "Neue Session in neuem Tab"
    assert get_locale("../de") is None
    assert get_locale("NOT-A-LANGUAGE") is None
    # Adding fr.json later must not require changing this test.

    app_source = files("cli_agent.interfaces").joinpath("static", "app.js").read_text(encoding="utf-8")
    assert "window.cliAgentI18n" in app_source
    assert "void i18n.ready.then(() => {" in app_source
    assert "cli-agent-language-change" in app_source
    assert "replaceState(null" in app_source  # Browser token handling is unchanged.


def test_new_locale_json_becomes_available_without_code_changes(monkeypatch, tmp_path):
    import json
    from cli_agent.interfaces import web_ui_locales

    (tmp_path / "en.json").write_text('{"hello": "Hello"}', encoding="utf-8")
    (tmp_path / "fr.json").write_text('{"hello": "Bonjour"}', encoding="utf-8")
    (tmp_path / "junk.json").write_text("invalid JSON", encoding="utf-8")
    (tmp_path / "evil..json").write_text('{"hello": "bad"}', encoding="utf-8")
    monkeypatch.setattr(web_ui_locales, "_catalog_dir", lambda: tmp_path)
    assert web_ui_locales.available_locales() == ["en", "fr"]
    assert web_ui_locales.get_locale("fr") == {"hello": "Bonjour"}
    assert web_ui_locales.get_locale("fr-FR") is None
    assert web_ui_locales.get_locale("../en") is None
    (tmp_path / "fr.json").write_text('{"hello": 123}', encoding="utf-8")
    assert web_ui_locales.available_locales() == ["en"]


def test_browser_scripts_have_valid_javascript_syntax():
    import shutil
    import subprocess
    import pytest

    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is not installed")
    for filename in ("i18n.js", "app.js"):
        asset = files("cli_agent.interfaces").joinpath("static", filename)
        result = subprocess.run(
            [node, "--check", str(asset)],
            capture_output=True, text=True, check=False, timeout=20,
        )
        assert result.returncode == 0, result.stderr


def test_i18n_language_detection_switch_and_persistence_with_node(tmp_path):
    import json
    import shutil
    import subprocess
    import pytest
    from cli_agent.interfaces.web_ui_api import API_I18N_JS
    from cli_agent.interfaces.web_ui_locales import get_locale

    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is not installed")
    catalogs = {
        "en": get_locale("en"), "de": get_locale("de"),
        "fr": {"session.new": "Nouvelle session"},
    }
    script = "const catalogs = " + json.dumps(catalogs, ensure_ascii=True) + ";\n" + r"""
const vm = require("node:vm");
const fs = require("node:fs");
const assert = require("node:assert/strict");
const elements = {
  label: {dataset: {i18n: "session.new"}, textContent: ""},
  placeholder: {dataset: {i18nPlaceholder: "composer.placeholder"},
    setAttribute(name, value) { this[name] = value; }},
  aria: {dataset: {i18nAriaLabel: "commands.label"},
    setAttribute(name, value) { this[name] = value; }},
  select: {
    value: "", options: [],
    replaceChildren() { this.options = []; },
    add(option) { this.options.push(option); },
    addEventListener(name, callback) { this.onChange = callback; }
  }
};
const document = {
  documentElement: {lang: ""},
  querySelectorAll(selector) {
    if (selector === "[data-i18n]") return [elements.label];
    if (selector === "[data-i18n-placeholder]") return [elements.placeholder];
    if (selector === "[data-i18n-aria-label]") return [elements.aria];
    return [];
  },
  getElementById(name) { return name === "language-select" ? elements.select : null; }
};
const events = {};
const store = {};
const window = {
  localStorage: {
    getItem(key) { return store[key] ?? null; },
    setItem(key, value) { store[key] = value; }
  },
  addEventListener(type, callback) { events[type] = callback; },
  dispatchEvent(event) { this.lastEvent = event; }
};
const requests = [];
async function fetch(url) {
  requests.push(url);
  if (url === "/assets/i18n/locales.json") {
    return {ok: true, json: async () => ["en", "de", "fr"]};
  }
  const name = url.replace("/assets/i18n/", "").replace(".json", "");
  if (!Object.hasOwn(catalogs, name)) return {ok: false};
  return {ok: true, json: async () => catalogs[name]};
}
const sandbox = {
  window, document, fetch,
  Option: class { constructor(label, value) { this.label = label; this.value = value; } },
  navigator: {languages: ["fr-FR", "de-DE", "en-US"]},
  CustomEvent: class { constructor(type, options) { this.type = type; this.detail = options.detail; } }
};
vm.runInNewContext(fs.readFileSync(process.argv[2], "utf8"), sandbox);
(async () => {
  await window.cliAgentI18n.ready;
  assert.equal(document.documentElement.lang, "fr");
  assert.deepEqual(elements.select.options.map(x => x.value), ["en", "de", "fr"]);
  assert.equal(elements.label.textContent, "Nouvelle session");
  assert.equal(elements.placeholder.placeholder, "Message to cli-agent"); // Fallback for missing fr key.
  assert.equal(elements.select.value, "fr");
  await window.cliAgentI18n.setLocale("en");
  assert.equal(document.documentElement.lang, "en");
  assert.equal(elements.label.textContent, "New session in new tab");
  assert.equal(elements.aria["aria-label"], "Local commands");
  assert.equal(store["cli-agent-ui-language"], "en");
  assert.equal(window.lastEvent.type, "cli-agent-language-change");
  assert.equal(window.cliAgentI18n.t("tools.group", {count: 3}), "Tool calls (3)");
  events.storage({key: "cli-agent-ui-language", newValue: "de-DE"});
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(document.documentElement.lang, "de");
  assert.equal(store["cli-agent-ui-language"], "en"); // Storage event does not persist.
  assert.equal(elements.label.textContent, "Neue Session in neuem Tab");
  const accepted = await window.cliAgentI18n.setLocale("unsupported");
  assert.equal(accepted, false);
  assert.equal(document.documentElement.lang, "de");
  assert(requests.includes("/assets/i18n/fr.json"));
  console.log("ok");
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    # Avoid Windows command-line length limits and subprocess pipe reader
    # hangs (observed on Python 3.14) by passing the scripts and output as files.
    script_path = tmp_path / "i18n-test.cjs"
    script_path.write_text(script, encoding="utf-8")
    source_path = tmp_path / "i18n.js"
    source_path.write_text(API_I18N_JS, encoding="utf-8")
    stdout_path = tmp_path / "node.stdout"
    stderr_path = tmp_path / "node.stderr"
    with stdout_path.open("wb") as stdout, stderr_path.open("wb") as stderr:
        result = subprocess.run(
            [node, str(script_path), str(source_path)],
            stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr, timeout=20, check=False,
        )
    assert result.returncode == 0, stderr_path.read_text(encoding="utf-8")
    assert stdout_path.read_text(encoding="utf-8").strip() == "ok"


def test_connection_status_survives_language_changes():
    """A disconnected or terminated session must never show stale metadata."""
    import shutil
    import subprocess
    import pytest
    from cli_agent.interfaces.web_ui import INDEX_HTML
    from cli_agent.interfaces.web_ui_api import API_APP_JS

    # Static locale application runs before app.js and must not overwrite a
    # runtime-owned status on later language switches.
    assert 'id="session-meta" class="meta" data-i18n=' not in INDEX_HTML
    start = API_APP_JS.index("  let currentSessionMetadata = null;")
    end = API_APP_JS.index("  function renderSelectedWorkingMessages()", start)
    status_logic = API_APP_JS[start:end]
    assert 'setSessionStatus("error.invalidLink")' in API_APP_JS
    assert 'setSessionStatus("session.ended")' in API_APP_JS
    assert 'setSessionStatus("session.bindingLost")' in API_APP_JS
    assert 'setSessionStatus("session.openFailed")' in API_APP_JS
    assert 'setSessionStatus("session.meta")' in API_APP_JS
    assert 'window.addEventListener("cli-agent-language-change", renderSessionMeta);' in API_APP_JS

    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is not installed")
    script = (
        '''
const assert = require("node:assert/strict");
const meta = {textContent: ""};
const localeListeners = {};
const window = {addEventListener(type, callback) { localeListeners[type] = callback; }};
let locale = "en";
const translations = {
  en: {"connection.establishing": "Connecting", "error.invalidLink": "Invalid link",
    "session.ended": "Session ended", "session.bindingLost": "Lease lost",
    "session.openFailed": "Open failed", "session.noneMcp": "(none)"},
  de: {"connection.establishing": "Verbinden", "error.invalidLink": "Ungültiger Link",
    "session.ended": "Session beendet", "session.bindingLost": "Verbindung verloren",
    "session.openFailed": "Öffnen fehlgeschlagen", "session.noneMcp": "(keine)"}
};
function t(key, values = {}) {
  if (key === "session.meta") return (locale === "en" ? "Model: " : "Modell: ") + values.model + " · Skills: " + values.skills;
  if (key === "session.noneSkills") return locale === "en" ? "(none active)" : "(keine aktiv)";
  if (key === "session.availableSkills") return (locale === "en" ? "Other: " : "Weitere: ") + values.skills;
  return translations[locale][key] ?? key;
}
''' + status_logic + '''
assert.equal(meta.textContent, "Connecting");
assert.equal(typeof localeListeners["cli-agent-language-change"], "function");
currentSessionMetadata = {workspace: "/test", model: "model-x", servers: ""};
setSessionStatus("session.meta");
assert.equal(meta.textContent, "Model: model-x · Skills: (none active)");
updateSkillMetadata({active_skills: ["table-tennis"], available_skills: ["table-tennis", "pdf"]});
assert.equal(meta.textContent, "Model: model-x · Skills: table-tennis · Other: pdf");
updateSkillMetadata({active_skills: ["pdf", "table-tennis"], available_skills: ["table-tennis", "pdf"]});
assert.equal(meta.textContent, "Model: model-x · Skills: pdf, table-tennis");
for (const [key, en, de] of [
  ["session.ended", "Session ended", "Session beendet"],
  ["session.bindingLost", "Lease lost", "Verbindung verloren"],
  ["session.openFailed", "Open failed", "Öffnen fehlgeschlagen"],
  ["error.invalidLink", "Invalid link", "Ungültiger Link"]
]) {
  locale = "en"; setSessionStatus(key);
  assert.equal(meta.textContent, en);
  locale = "de"; localeListeners["cli-agent-language-change"]();
  assert.equal(meta.textContent, de);
  locale = "en"; localeListeners["cli-agent-language-change"]();
  assert.equal(meta.textContent, en);
}
setSessionStatus("session.meta");
locale = "de"; localeListeners["cli-agent-language-change"]();
assert.equal(meta.textContent, "Modell: model-x · Skills: pdf, table-tennis");
console.log("ok");
'''
    )
    result = subprocess.run(
        [node, "-e", script], text=True, encoding="utf-8",
        capture_output=True, timeout=20, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


def test_custom_end_session_label_survives_app_startup_and_language_changes():
    """app.js must not replace a project label with the i18n translation."""
    from cli_agent.interfaces.web_ui import render_index_html
    from cli_agent.settings.config import UiButtonsConfig, UiConfig

    html = render_index_html(
        UiConfig(buttons=UiButtonsConfig(labels={"end_session": "Schließen"})),
    )
    from html.parser import HTMLParser

    class ButtonParser(HTMLParser):
        def __init__(self):
            super().__init__()
            self.in_quit = False
            self.quit_attrs = {}
            self.quit_text = []

        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            if tag == "button" and attrs.get("id") == "quit":
                self.in_quit = True
                self.quit_attrs = attrs

        def handle_data(self, data):
            if self.in_quit:
                self.quit_text.append(data)

        def handle_endtag(self, tag):
            if self.in_quit and tag == "button":
                self.in_quit = False

    parser = ButtonParser()
    parser.feed(html)
    assert "".join(parser.quit_text) == "Schließen"
    assert "data-i18n" not in parser.quit_attrs

    js = files("cli_agent.interfaces").joinpath("static", "app.js").read_text(encoding="utf-8")
    assert 'quit.textContent = t("session.end")' not in js
    assert 'const quit = document.getElementById("quit");' in js
    # The normal translation pipeline remains responsible for default labels.
    i18n = files("cli_agent.interfaces").joinpath("static", "i18n.js").read_text(encoding="utf-8")
    assert 'document.querySelectorAll("[data-i18n]")' in i18n


def test_send_stop_replacement_tracks_cancellable_run_state():
    """Send and Stop share a place, but Stop must require a real runId."""
    import shutil
    import subprocess
    import pytest

    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is not installed")

    source = API_APP_JS
    start = source.index("  function setBusy(value) {")
    end = source.index("  function resetPendingCommand()", start)
    set_busy = source[start:end]
    script = r'''
const assert = require("node:assert/strict");
let busy = false;
let sessionId = "session";
let runId = null;
let attachImages = null;
let pendingCommand = null;
const prompt = {disabled: false, focus() {}};
const send = {disabled: false, hidden: false};
const stopRun = {disabled: false, hidden: true};
const pausedActions = {hidden: true};
const resumeRun = {}, endRun = {};
let pausedInterruptId = null, pauseRequestPending = false, pauseSubmitting = false;
const t = key => key;
const showWorkingContext = {disabled: false};
const resetHistory = {disabled: false};
let editSystemPrompt = null;
let systemPromptDialog = null;
const quit = {disabled: false};
const commandButtons = [];
const cancelCommand = {disabled: false};
const document = {querySelectorAll() {return [];}};
''' + set_busy + r'''
setBusy(false);
assert.equal(send.hidden, false);
assert.equal(stopRun.hidden, true);
assert.equal(send.disabled, false);

setBusy(true); // Bootstrapping or non-AG-UI command, no cancellable run.
assert.equal(send.hidden, false);
assert.equal(send.disabled, true);
assert.equal(stopRun.hidden, true);

runId = "run-1";
setBusy(true);
assert.equal(send.hidden, true);
assert.equal(stopRun.hidden, false);
assert.equal(stopRun.disabled, false);
pauseRequestPending = true;
setBusy(true);
assert.equal(stopRun.disabled, true);
assert.equal(stopRun.textContent, "composer.pausing");
pausedInterruptId = "interrupt";
runId = null;
setBusy(true);
assert.equal(send.hidden, true);
assert.equal(stopRun.hidden, true);
assert.equal(pausedActions.hidden, false);
assert.equal(resumeRun.disabled, false);
assert.equal(endRun.disabled, false);
pauseSubmitting = true;
setBusy(true);
assert.equal(resumeRun.disabled, true);
assert.equal(endRun.disabled, true);
pauseSubmitting = false;
runId = null;
setBusy(false);
assert.equal(send.hidden, false);
assert.equal(stopRun.hidden, true);
assert.equal(send.disabled, false);

sessionId = null;
setBusy(true);
assert.equal(send.hidden, false);
assert.equal(send.disabled, true);
assert.equal(stopRun.hidden, true);
// The optional editor must not break the default (absent) controls.
// With the editor enabled, enforce the same idle/session rules.
sessionId = "session";
editSystemPrompt = {disabled: true};
systemPromptDialog = {};
setBusy(false);
assert.equal(editSystemPrompt.disabled, false);
setBusy(true);
assert.equal(editSystemPrompt.disabled, true);
setBusy(false);
assert.equal(editSystemPrompt.disabled, false);
sessionId = null;
setBusy(false);
assert.equal(editSystemPrompt.disabled, true);
sessionId = "session";
systemPromptDialog = null;
setBusy(false);
assert.equal(editSystemPrompt.disabled, true);
console.log("ok");
'''
    result = subprocess.run(
        [node, "-e", script], text=True, encoding="utf-8",
        capture_output=True, check=False, timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


def test_composer_placeholder_uses_configured_title_across_i18n_changes():
    from importlib.resources import files
    from cli_agent.interfaces.web_ui_api import API_APP_JS, API_I18N_JS

    import json
    catalog_dir = files("cli_agent.interfaces").joinpath("static", "i18n")
    en = json.loads(catalog_dir.joinpath("en.json").read_text(encoding="utf-8"))
    de = json.loads(catalog_dir.joinpath("de.json").read_text(encoding="utf-8"))
    assert en["composer.placeholder"].format(name="SignalDeck") == "Message to SignalDeck"
    assert de["composer.placeholder"].format(name="SignalDeck") == "Nachricht an SignalDeck"
    assert 'const appTitle = document.documentElement.dataset.appTitle || "cli-agent"' in API_APP_JS
    assert 't("composer.placeholder", {name: appTitle})' in API_APP_JS
    assert 'prompt.placeholder = composerPlaceholder();' in API_APP_JS
    assert 'prompt.placeholder = t("composer.placeholder");' not in API_APP_JS
    assert 'document.documentElement.dataset?.appTitle || "cli-agent"' in API_I18N_JS


def test_restored_context_has_explicit_preview_indicator_in_ui():
    from cli_agent.interfaces.web_ui import render_index_html
    from cli_agent.interfaces.web_ui_api import API_APP_JS
    from cli_agent.settings.config import UiConfig

    page = render_index_html(UiConfig())
    assert 'id="context-restored-note"' in page
    assert 'data-i18n="context.restoredPreview"' in page
    assert 'currentContextPayload.restored_preview === true' in API_APP_JS
    assert 'contextRestoredNote.hidden =' in API_APP_JS


def test_knowledge_context_is_selectable_in_working_context_view():
    from importlib.resources import files
    from cli_agent.interfaces.web_ui_api import API_APP_JS

    assert "payload.knowledge_runs" in API_APP_JS
    assert "knowledgeRun.messages" in API_APP_JS
    assert "knowledgeRun.tools" in API_APP_JS
    assert "knowledgeRun.last_response" in API_APP_JS
    catalog_dir = files("cli_agent.interfaces").joinpath("static", "i18n")
    import json
    for language in ("en", "de"):
        catalog = json.loads(catalog_dir.joinpath(language + ".json").read_text(encoding="utf-8"))
        assert "context.knowledgeInitial" in catalog
        assert "context.knowledgeReentry" in catalog
        assert "context.knowledgeDetails" in catalog


def test_planning_context_is_selectable_in_working_context_view():
    from importlib.resources import files
    from cli_agent.interfaces.web_ui_api import API_APP_JS
    import json

    assert "payload.planning_run" in API_APP_JS
    assert "planningRun.messages" in API_APP_JS
    assert "planningRun.tools" in API_APP_JS
    assert "planningRun.last_response" in API_APP_JS
    catalog_dir = files("cli_agent.interfaces").joinpath("static", "i18n")
    for language in ("en", "de"):
        catalog = json.loads(catalog_dir.joinpath(language + ".json").read_text(encoding="utf-8"))
        assert "context.planningRun" in catalog
        assert "context.knowledgePlanning" in catalog
        assert "context.planningDetails" in catalog


def test_manual_browser_token_dialog_and_bootstrap_retry():
    import shutil
    import subprocess
    import pytest
    from cli_agent.interfaces.web_ui import INDEX_HTML
    from cli_agent.interfaces.web_ui_api import API_APP_JS

    assert 'id="browser-token-input" type="password"' in INDEX_HTML
    assert 'id="browser-token-form" method="dialog"' in INDEX_HTML
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is not installed")
    start = API_APP_JS.index("  function tokenFromFragment()")
    end = API_APP_JS.index("  // In-process API transport;", start)
    dialog_logic = API_APP_JS[start:end]
    start = API_APP_JS.index("  async function bootstrap()")
    end = API_APP_JS.index("      sessionId = response.session_id;", start)
    bootstrap_logic = API_APP_JS[start:end] + "\n    } catch (error) { throw error; }\n  }\n"
    script = r"""
const assert = require("node:assert/strict");
const listeners = {};
const elements = {
  "browser-token-dialog": {
    open: false, addEventListener(type, cb) { listeners[type] = cb; },
    showModal() { this.open = true; }, close() { this.open = false; }
  },
  "browser-token-form": {
    addEventListener(type, cb) { listeners[type] = cb; },
    removeEventListener(type, cb) { if (listeners[type] === cb) delete listeners[type]; }
  },
  "browser-token-input": {value: "", focus() {}},
  "browser-token-submit": {},
  "browser-token-error": {}
};
const storage = new Map();
const window = {
  location: {hash: "", pathname: "/", search: ""},
  history: {replaceState() {}},
  sessionStorage: {
    getItem: key => storage.get(key) ?? null,
    setItem: (key, value) => storage.set(key, value),
    removeItem: key => storage.delete(key)
  }
};
const document = {getElementById: name => elements[name]};
function setSessionStatus() {}
const requests = [];
async function api(path, method, body) {
  requests.push({path, method, body, token});
  if (token !== "good-token") throw Object.assign(new Error("Rejected"), {status: 403});
  return {json: async () => ({session_id: "new-session"})};
}
""" + dialog_logic + bootstrap_logic + r"""
function submit(value) {
  tokenInput.value = value;
  listeners.submit({preventDefault() {}});
}
(async () => {
  const running = bootstrap();
  assert.equal(tokenDialog.open, true);
  assert.equal(requests.length, 0);
  submit("wrong-token");
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(tokenDialog.open, true);
  assert.equal(tokenError.hidden, false);
  assert.equal(storage.has("cli-agent-browser-token"), false);
  assert.equal(tokenInput.value, "");
  submit(" good-token ");
  await running;
  assert.equal(tokenDialog.open, false);
  assert.equal(requests.length, 2);
  assert.equal(requests[1].token, "good-token");
  assert.deepEqual(requests[1].body, {});
  assert.equal(storage.get("cli-agent-browser-token"), "good-token");
  assert.equal(tokenInput.value, "");
  // Existing automatic URL-fragment and reload behavior remains available.
  window.location.hash = "#token=link-token";
  assert.equal(tokenFromFragment(), "link-token");
  window.location.hash = "";
  assert.equal(tokenFromFragment(), "link-token");
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    result = subprocess.run(
        [node, "-e", script], text=True, encoding="utf-8",
        capture_output=True, timeout=20, check=False,
    )
    assert result.returncode == 0, result.stderr


def test_browser_image_composer_counts_new_message_bytes():
    """Execute the actual addImages handler, including its queued-file budget."""
    import shutil
    import subprocess
    import pytest

    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is not installed")
    start = API_APP_JS.index("  const MAX_IMAGE_BYTES")
    end = API_APP_JS.index("  function imageElement", start)
    constants = API_APP_JS[start:end]
    start = API_APP_JS.index("  async function addImages(files)")
    end = API_APP_JS.index("  if (attachImages && imageFiles)", start)
    handler = API_APP_JS[start:end]
    script = r'''
const assert = require("node:assert/strict");
const t = key => key;
const attachmentPane = {};
const imageFiles = {value: ""};
let busy = false;
let pendingCommand = null;
let sessionId = "session";
let aguiMessages = [];
const errors = [];
let renders = 0;
const showApiError = error => errors.push(error.message);
const renderImagePreviews = () => { renders++; };

function png(size) {
  const bytes = Buffer.alloc(size, 97);
  Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]).copy(bytes);
  return {type: "image/png", size, bytes};
}
class FileReader {
  readAsDataURL(file) {
    this.result = "data:" + file.type + ";base64," + file.bytes.toString("base64");
    this.onload();
  }
}
function historicalImage(size, index) {
  const file = png(size);
  return {id: "user-" + index, role: "user", content: [
    {type: "text", text: "Question"},
    {type: "image", source: {type: "data", mimeType: file.type,
                             value: file.bytes.toString("base64")}}
  ]};
}
''' + constants + handler + r'''
(async () => {
  visionEnabled = true;
  // Previous images must not reduce the new message budget.
  aguiMessages = [historicalImage(MAX_IMAGE_BYTES, 0), historicalImage(MAX_IMAGE_BYTES, 1)];
  await addImages([png(MAX_IMAGE_BYTES), png(MAX_IMAGE_BYTES)]);
  assert.deepEqual(errors, [], "exactly 8 MiB must be accepted");
  assert.equal(selectedImages.length, 2);
  assert.equal(Buffer.from(selectedImages[0].data, "base64").length, MAX_IMAGE_BYTES);
  await addImages([png(8)]);
  assert.deepEqual(errors, ["composer.imageHistoryLimit"]);
  assert.equal(selectedImages.length, 2);
  selectedImages = [];
  errors.length = 0;
  await addImages([png(MAX_IMAGE_BYTES), png(MAX_IMAGE_BYTES - 7)]);
  assert.deepEqual(errors, []);
  await addImages([png(8)]);
  assert.deepEqual(errors, ["composer.imageHistoryLimit"]);
  assert.equal(selectedImages.length, 2);

  visionEnabled = false;
  selectedImages = [];
  errors.length = 0;
  await addImages([png(8)]);
  assert.equal(selectedImages.length, 0);
  assert.deepEqual(errors, []);
})().catch(error => { console.error(error); process.exitCode = 1; });
'''
    result = subprocess.run(
        [node, "-e", script], text=True, encoding="utf-8",
        capture_output=True, timeout=20,
    )
    assert result.returncode == 0, result.stderr


def test_legacy_custom_composer_can_omit_image_attachment_controls():
    """Image attachments must remain optional for existing project templates."""
    from cli_agent.interfaces.ui_templates import render_ui_template
    from cli_agent.settings.config import UiConfig

    project_template = """
{% extends "cli_agent/index.html" %}
{% block composer %}
<form id="composer">
  <textarea id="prompt" required></textarea>
  <button id="send" type="submit">Send</button>
  <button id="stop-run" type="button" hidden>Stop</button>
</form>
{% endblock composer %}
"""
    html = render_ui_template(UiConfig(), project_template=project_template)
    default_html = render_ui_template(UiConfig())
    for element_id in ("image-attachments", "image-files", "attach-images", "image-previews"):
        assert f'id="{element_id}"' not in html
        assert f'id="{element_id}"' in default_html
    assert 'id="composer"' in html
    assert 'id="prompt"' in html
    assert 'id="send"' in html
    assert 'id="stop-run"' in html
