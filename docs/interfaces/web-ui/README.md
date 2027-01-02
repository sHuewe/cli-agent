# Web UI

[Interfaces](../README.md) · [Documentation](../../README.md)

- [Built-in Web UI and Agent API integration](web-ui-api.md)
- [UI customization and template blocks](web-ui-customization.md)

## Optional local browser UI

Install the optional web dependencies:

```powershell
pipx install "shuewe-cli-agent[web]"
```

Start the UI with:

```powershell
cli-agent --config config.toml --with-os-read --with-web-ui
```

Optionally add `--web-ui-port 8765` to use a fixed localhost port instead of
automatic port selection.

The browser uses the same agent capabilities and approval rules as the
terminal interface. The UI provides session management, chat, tool approval,
and inspection of model messages, tools, and active reference contexts.

The browser UI and Agent API are designed for localhost-only use and
do not provide a remote-access or reverse-proxy feature.

See [Browser UI](web-ui-api.md) and [Agent API](../api/README.md).

## Evidences

Open **LLM Context → Evidences** to inspect the selected agent run's committed
findings, including type, validation status and source references (S/C/E). The
list refreshes every two seconds while the tab is visible, including during an
active run. It is not a view of the last model request. The main run shows the
coordinator's current evidence state. Sub-runs show their own committed findings
(read-only), including findings not promoted to the coordinator. Sub-run states
are retained with the current task's other diagnostics, not persisted as separate
saved sessions. Planning, Knowledge, validation and cleanup have no separate
Evidence state.

Click a source reference on a finding or in the editor's source catalog to
inspect its stored textual snapshot. The lookup is scoped to the selected run;
E references resolve the original immutable evidence revision, not the current
statement. A source may be unavailable because of existing registry or storage
limits. Original text is read on demand in bounded pages (65,536 characters),
without executing tools, reading live files or revalidating evidence. Images and
binary attachments are not retrieved by this textual inspector. Source details
are not included in the periodic list response or AG-UI state.

When the session is idle or manually paused in Main, users can add, edit or delete main-run findings. A paused Sub-run permits inspection only. Existing IDs
remain stable on edit; additional source references are optional and must refer
to registered session snapshots. Without references, the user's assertion is
registered as a new immutable context source. A manually added or edited finding
has status `user_provided` rather than `supported`: no LLM validation is invoked.
The agent may cite it as a user premise, but cannot update, delete or consolidate
it automatically. Users can change it again or remove it. Historical evidence
source versions remain immutable. Saved sessions include manual findings;
resetting history clears them with the rest of the evidence state.

During an active run the composer offers **Pause**. The request is cooperative:
the current model request, tool batch, evidence validation and preparation
phases finish before the next safe Main or Sub-run model request boundary. If the run
finishes first, it completes normally. Once paused, the composer offers
**Resume** and **End run**. Resume keeps the same agent turn and, for Main, includes
the updated findings in the next model prompt; End run does not undo
completed tool effects. Reloading the tab restores the paused controls.
Writes remain rejected during execution, pending approvals and frontend
tool handoffs and delegated runs, even if a delegated run is manually paused.
The read/write API is browser-authenticated and bound to the owning tab's lease,
outside the AG-UI run protocol. The tab is hidden when evidence is disabled or when
`ui.buttons.show_evidences = false` (presentation only). Its label override is retained.
The LLM Context button must be visible to open the inspector.


## Project-specific browser UI settings

The optional browser UI can be customized without changing its HTML or
JavaScript. Put the following in the workspace's
`.cli-agent/project.toml` (or in the ordinary user configuration):

```toml
[ui]
title = "SignalDeck AI"
show_metadata = false
default_language = "de"

[ui.buttons]
new_session = false
list_sessions = false
reset_history = false
show_working_context = false
show_evidences = true
end_session = true
language_selector = false

[ui.buttons.commands]
tokens = false
add_web_context = false
clear_web_context = false
enable = false
disable = false
```

Buttons can also use individual `visible` and `label` settings, alongside
the original boolean syntax. A custom label stays unchanged when the UI
language changes:

```toml
[ui.buttons]
new_session = false
list_sessions = true

[ui.buttons.reset_history]
label = "Neu"       # visible = true by default

[ui.buttons.commands.tokens]
label = "Verbrauch"
visible = true
```

To hide a button using the table form, set `visible = false`.
Unspecified labels continue to use the normal language translations.

All fields are optional. The default title is `cli-agent`; all controls
remain visible unless explicitly disabled. The header spans the complete
window width with no outer top/side margin; the conversation area stays
centered and width-limited. `show_metadata = false` hides the workspace,
model and MCP description beneath the title, vertically centering the title
next to its icon. The default is `true`. Without a configured default
language the browser's preferred language is used, as before. When the
language selector is visible, a previously saved manual selection takes
precedence over `default_language`. When the selector is hidden, the
configured default is used regardless of saved preferences (or the browser
language when no default is set). Languages must have a packaged translation
catalog (currently English and German).

Button settings control *visibility only*. They do not revoke server-side
permissions, remove API endpoints, or disable agent tools. Approval and
security policy remain enforced separately.

See the [complete UI customization and Jinja block reference](web-ui-customization.md).

### Tool-call display in the chat

The main chat's collapsible tool-call groups show localized display names
for the built-in OS, Data, Knowledge, Evidence, Skill, Sandbox and other
product tools. Dynamically named A2A and Skill tools have localized
label templates. Unknown external tools keep their technical names.
The original technical name is also available on hover.

Use the exact technical tool name as a key under `[ui.tools]` in the
user configuration or workspace `.cli-agent/project.toml`:

```toml
[ui.tools]
agent__create_plan = false
agent__update_plan = false
agent__complete_plan_step = false
agent__add_evidence = false
os__read_file = "Projektdatei lesen"
final_result = true

[ui.tools.custom__search]
de = "Dokumente recherchieren"
en = "Search documents"
```

| Value | Chat display |
| --- | --- |
| Omitted | Packaged default (localized name or technical name; `final_result` hidden if emitted). |
| `false` | Hide the tool's chat row. Hidden-only groups are not displayed. |
| `true` | Show the tool with its packaged default label, overriding a hidden or renamed setting. |
| String | Show the tool with this fixed label in every language. |
| Table of locale → label | Show the tool with a language-specific label; absent locales use the packaged default. |

The precedence is **project > user > packaged defaults**, independently
for each tool. Two locale tables merge by language; otherwise the explicit
project entry replaces the user entry. The effective table accepts up to
512 exact tool names (at most 256 characters each). Labels are plain text,
at most 120 characters, without control characters; locale keys must name
packaged UI languages. As with other UI settings,
restart the UI to apply configuration changes. Changing the UI language
updates already displayed localized tool labels.

This setting is **presentation only**. The LLM Context dialog, actual
tool names, prompts, tool availability, AG-UI messages, approvals and audit
logs are unchanged. Approval dialogs cannot be hidden by this setting.
A hidden tool row with a valid published artifact is made visible so its
authenticated download button remains accessible. The group count includes
only visible rows. No raw tool arguments or results are added to the chat.

### Inspecting LLM tools

The **LLM Context → Tools** tab lists the raw tool names, descriptions and full
JSON definitions from the latest model request of the selected agent run (main,
planning, Knowledge or sub-run). Evidence validation and cleanup run without
function tools. The list is diagnostic: tool label/hiding overrides in the main
chat do not apply, and historical tool definitions cannot be changed.

Below it, **Current session tools** previews the main agent's available tools
while idle, including built-in capabilities and active skill tools. The
session's existing MCP/A2A toggles remain available here, including disabled
tools that are not currently offered. Other tools are read-only in this view.
During a run the session preview is omitted because a sub-run may temporarily
own a different skill/evidence state; select the relevant run to inspect its
actual model request. Changes to session settings affect future model requests,
not the recorded definitions from a previous request. Restored sessions have
no historical tool snapshot until a new model request is made.

With tool deferring enabled, the last model request distinguishes directly
offered tools, tools activated during that run, and deferred entries that were
only included in the compact catalogue. Deferred entries have only the name
and description that the model received, not a JSON schema. The idle session
preview instead marks the initial visibility of each authorized tool in a
fresh Main phase; it still offers the full definitions for inspection. Use the
run selector to inspect a worker's independent discovery state. Refresh the
dialog to inspect newly activated tools after another model request.

### Themes and additional stylesheets

The built-in UI provides two complete color themes, selected via the workspace's
`.cli-agent/project.toml`:

```toml
[ui]
title = "SignalDeck AI"
theme = "dark"  # "bright" (default), or "dark"
stylesheets = ["ui/branding.css", "ui/dashboard.css"]
```

The built-in stylesheet loads first, then the selected theme, then the custom
CSS files **in the given order** so subsequent rules can override preceding
ones. Custom files are read from `.cli-agent/ui/` and served from isolated,
allowlisted local URLs under `/assets/ui/`. Each entry must be a simple
`ui/<name>.css` filename; symlinks, junctions, hardlinks, path traversal,
and files above the size limit are rejected. Project CSS is trusted
application configuration (not generated by the LLM). Existing CSP remains
unchanged; external CSS imports and inline script/style execution are not
enabled. The same configuration works with or without a custom Jinja
template.

### Project-specific Jinja2 templates

The built-in UI is a packaged Jinja2 template. Set
`template = "ui/custom.html"` under `[ui]` in `.cli-agent/project.toml`,
and create `.cli-agent/ui/custom.html` (a UTF-8 regular file with no links).

Example:
```jinja2
{% extends "cli_agent/index.html" %}

{% block app_info %}
  <div class="project-info">
    {{ self.app_title() }}
    <p>Specialized AI assistant</p>
    {{ self.session_meta() }}
  </div>
{% endblock %}

{% block header_buttons %}
  <div class="header-actions">
    {{ self.button_language_selector() }}
    {{ self.button_show_working_context() }}
    <span>Project controls</span>
    {{ self.button_new_session() }}
    {{ self.button_list_sessions() }}
    {{ self.button_reset_history() }}
    {{ self.button_end_session() }}
  </div>
{% endblock %}
```

Nested extension blocks include `header_row`, `app_info`, `app_icon`,
`app_title`, `session_meta`, `header_buttons`, `button_*`, `commands`,
`command_*`, `chat`, `composer`, `dialogs` and its individual
dialog blocks, as well as `extra_head` and `footer`. Use
`{{ self.name_of_block() }}` to reuse a component in a different order,
or `{{ super() }}` to retain and extend a parent block.

The default top-left logo is created from CSS, not a downloaded image.
It is now implemented inside the `app_icon` block, which can be overridden
independently. For a quick change without overriding templates, configure:

```toml
[ui]
icon = "⚡"  # A short symbol or emoji
```

Set `icon = "ui/logo.png"` to use a project image from
`.cli-agent/ui/logo.png` instead. PNG, JPEG and WebP are supported,
up to 1 MiB. SVG, external URLs and nested paths are not accepted.

The browser tab uses the same icon: project images are used directly,
symbols become a local SVG favicon, and unset/empty icons show the
built-in logo in the tab. The favicon can be customized separately through
the Jinja2 `favicon` block.

Omit `icon` for the built-in CSS logo, or set `icon = ""` to hide
the icon. A Jinja2 override of `app_icon` may instead render custom
markup, including an inline SVG. The existing CSP blocks external images,
so use inline markup or a CSS-designed icon.

The JavaScript still relies on certain DOM elements being present exactly
once, even if a control is hidden. Project templates are rendered once at startup in a disposable worker with a wall-clock deadline and bounded generated output, then validated and served from an immutable snapshot. The deadline is not a hard OS memory quota for all intermediate template evaluation. The normal Content-Security-Policy is preserved, so arbitrary
inline scripts and styles are not permitted. These project templates are
trusted local application configuration, not a safe way to render
untrusted user/LLM-controlled template source. Custom templates and CSS also
control the presentation of tool approvals; review them before approving tools
in a project. See [approval integrity and the UI trust boundary](web-ui-customization.md#compatibility-and-safety).
