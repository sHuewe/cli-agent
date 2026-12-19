# cli-agent v1.2.0 – Migrationsplan auf Pydantic AI und Harness

**Arbeitstitel des Releases:** Native-first Agent Engine

**Stand:** 18.12.2026 · Architektur- und Arbeitsplan, noch keine Umsetzung

## 1. Ziel und Leitplanken

cli-agent wird intern auf **Pydantic AI Core und Pydantic AI Harness** umgestellt. Ziel ist eine deutlich kleinere, wartbarere Eigenimplementierung, nicht lediglich eine neue Verpackung der bisherigen Agent Engine.

- Standardkomponenten haben Vorrang. Erst native Funktionen konfigurieren, dann vorhandene Hooks, Toolsets und Backends erweitern; eigene Capabilities nur für tatsächlich fehlende Fachfunktionalität.
- CLI, Web UI, SDK, Agent API/AG-UI, A2A, Flow Runner und bestehende funktionale Konfigurationen bleiben nach außen kompatibel. Auch bisherige Events, Approval-Verhalten, Checkpoint-Semantik, Ausgabeformate und Sicherheitsentscheidungen bleiben erhalten.
- **Bewusste Breaking Change: Tool-Namen.** Für native Tools werden die offiziellen Pydantic-AI-/Harness-Namen verwendet, nicht die bisherigen cli-agent-Namen durch Alias- oder Rename-Adapter nachgebildet. Bestehende Flows, Tool-Aufrufe und namensbasierte Konfigurationen werden gezielt migriert. Native Tool-Schemas werden dort übernommen, wo dies zur direkten Verwendung der Standardkomponente notwendig ist; weitere Änderungen der öffentlichen Schnittstellen sind nicht beabsichtigt.
- Die Phasen `image_extraction`, `planning`, `knowledge`, `main` und `evidence_validation` sowie ihre bisherige Aktivierung/Deaktivierung über Konfiguration bleiben erhalten. Die bestehenden Aufruf- und Reentry-Regeln werden übernommen; die Knowledge Phase kann auch adaptiv aufgerufen werden.
- Admin-Config und Sicherheitsgrenzen bleiben verbindlich. Berechtigungen werden zur tatsächlichen Ausführung geprüft, nicht nur bei der Tool-Anzeige oder im Prompt.
- Kein allgemeines Terminal, keine Host-Shell, kein unkontrollierter Code-Interpreter, keine implizite Freigabe zusätzlicher Tools. Netzwerk-, Datei-, Sandbox-, Logging- und Approval-Regeln gelten unabhängig von der Engine.
- Die bisher vorgesehenen On-Premises-/Offline-Betriebsarten bleiben erhalten. Keine neue Pflicht zu einem Cloud-Dienst, Logfire oder einer Datenbank.
- Antwortqualität wird separat anhand der bestehenden Evaluationsszenarien verglichen; sie ist nicht Bestandteil der deterministischen Contract-Tests.

### Entscheidungsregel für jede Komponente

1. **Native:** vorhandene Pydantic-AI-/Harness-Komponente direkt verwenden.
2. **Adapter:** nur Konfiguration, kompatible Produktschnittstellen, Sicherheit oder fehlende Anschlusslogik ergänzen; keine Adapter zur Erhaltung alter Tool-Namen.
3. **Eigenimplementierung:** ausschließlich fachlich spezifische Funktion oder technisch nicht gleichwertig abbildbare Sicherheitsmechanik behalten.

Jeder Sub-PR dokumentiert, welche dieser drei Kategorien gilt, welche alte Implementierung entfallen kann und welche verbleibenden Unterschiede nachgewiesen oder behoben werden müssen. Keine Wrapper um komplette alte Agent Loops als Zielzustand.

## 2. Zielbild

| Bereich | Bevorzugte Umsetzung |
|---|---|
| Agent Loop, Modellkommunikation, Tool-Dispatch, strukturierte Outputs | Pydantic AI Core |
| Modellkonfiguration und sicherer HTTP-Transport | Native Provider/Modelle mit zentraler cli-agent-Netzwerkpolicy und schlankem Transportadapter |
| Planning | Harness `Planning` bzw. `PlanMode`, sofern die Semantik der separaten Phase abbildbar ist |
| Mehrstufige Phasensteuerung | Native `Agent`-Runs; optional Pydantic Graph für die feste Phasenorchestrierung, falls dadurch Eigenlogik entfällt |
| MCP-Verbindungen und Toolsets | Native MCP-/Toolset-Integration, eingeschränkt durch die bestehende Policy |
| Approvals | Native Deferred Tools / Approval-Mechanismen; cli-agent behält Entscheidung, Sitzungsumfang und UI-Protokoll |
| Workspace-Dateizugriffe | Harness `FileSystem` mit restriktivem Workspace-Backend und nativen Tool-Namen |
| Skills | Harness `Skills` und ggf. native verzögerte Capability-Aktivierung |
| Sandbox-Ausführung | Native lokale Container-/Workspace-Funktionalität prüfen; fehlende Isolation und Runtime-Regeln am Backend ergänzen |
| Knowledge (OKF, Chroma, Hybrid/Vector) | Native Agents, Toolsets und typisierte Auswahl; bestehende fachliche Backends weiterverwenden |
| Sub-Runs | Harness `SubAgents` mit fester, beschränkter Agent-Konfiguration und zentralen Budgets |
| Evidence | Native typisierte Tool-Argumente, strukturierte Outputs und Validatoren; fachliche Evidence-/Source-Logik bleibt |
| UI, SDK, A2A, Flows, Admin-Policy, Security Audit | Bestehende öffentliche Verträge und Produktfunktionalität (Ausnahme: dokumentierte Tool-Namensmigration) |

## 3. Branch- und Integrationsstrategie

- Ausgangspunkt: finaler, validierter Stand von v1.1.0, einschließlich der Engine-unabhängigen Contract-Tests aus [PR #369](https://github.com/sHuewe/cli-agent/pull/369). Falls der PR bis dahin noch offen ist, zuerst prüfen und integrieren.
- Integrationsbranch: `release/v1.2.0`.
- Die nachfolgend genannten Sub-PRs zielen jeweils auf diesen Release-Branch. Ein neuer Sub-PR baut auf den bereits integrierten Voraussetzungen auf.
- Während der Migration können Legacy- und neue Engine intern vorübergehend nebeneinander existieren. Nicht migrierte produktive Pfade bleiben bis zum Cutover auf einer vollständigen, getesteten Engine; keine unkontrollierten Fallbacks oder Wechsel mitten im Run. Die neue Engine wird zunächst über einen internen Test-/Entwicklungsweg ausgeführt, nicht als neues dauerhaftes öffentliches Konfigurationsfeature.
- Keine Änderung am stabilen v1.1.0-Branch für das Refactoring. Keine Versionsfreigabe, solange die neuen Pfade nicht die bestehenden Sicherheitsverträge erfüllen.

## 4. Geplante Sub-PRs

Die Nummerierung beschreibt die empfohlene Merge-Reihenfolge; unabhängige Arbeiten dürfen parallel erfolgen. Alle Arbeitstitel sind Vorschläge.

| Nr. | Arbeitstitel / Branch | Kurze Beschreibung | Voraussetzung |
|---|---|---|---|
| 01 | **Establish migration baseline** · `feature/v1.2-baseline` | Contract-Tests, Schnittstellen- und Sicherheitsinventar auf finalem v1.1.0-Stand konsolidieren; fehlende Verträge ergänzen, insbesondere Bildextraktion, reale Sandbox-Isolation, optionales Chroma und Web-UI-/SDK-Statusereignisse. Kompatibilitätsreferenz und Regressionsergebnisse festhalten; alte Tool-Namen als Referenz für eine explizite Migration erfassen. | v1.1.0 |
| 02 | **Introduce Pydantic AI foundation** · `feature/v1.2-pydantic-foundation` | Kompatible Versionen von Core und Harness pinnen; schlanken Agent-Factory-/Run-Context-Schnitt definieren. PoC mit realem HTTP-Testprovider, strukturiertem Output, Tool-Aufruf und Streaming. Die experimentellen Implementierungen aus pydantic-ai-experimental als Referenz nutzen, nicht ungeprüft kopieren. | 01 |
| 03 | **Native model providers and secure transport** · `feature/v1.2-model-providers` | Eigene ModelClients schrittweise durch native OpenAI-kompatible und Ollama-Integration ersetzen. Konfigurationsfelder, Vision-Modell-Fallback, Modell-/Timeout-Overrides und Usage erhalten. Host-Allowlist, Credential-Bindung, TLS, Redirect- und Proxy-Regeln zentral vor Netzwerkzugriff durchsetzen. | 02 |
| 04 | **Policy-aware toolsets, MCP and approvals** · `feature/v1.2-tool-policy` | Native Toolsets, MCP-Lifecycle und Deferred Tools verwenden. Admin-Profile, eingeschränkte Prozessumgebung, Schema- und Contract-Hash-Prüfung, Tool-Allowlist, Budgets, Ergebnisgrenzen und sichere Approval-Resume-Logik an den nativen Ausführungspfad anbinden. Native Tool-Namen und eindeutige Namespaces verwenden; MCP-/A2A- und direkte SDK-Aufrufe entsprechend anbinden. Namen, Allowlist-Einträge und Approvals explizit migrieren, ohne Freigaben ungeprüft auf neue Tools zu übertragen. | 03 |
| 05 | **Native Main Agent and session lifecycle** · `feature/v1.2-main-agent` | Main Loop durch native Agent-Runs ersetzen; History, Reset, Streaming, Cancellation, Usage, Systemprompt, JSON-/Schema-Ausgabe und Run-Events auf native Nachrichten/Events abbilden. Bestehende CLI-/SDK-/API-Verträge über eine dünne Fassade bedienen. Zunächst mit begrenztem, bereits migriertem Toolset testen. | 03–04 |
| 06 | **Harness FileSystem with workspace policy** · `feature/v1.2-filesystem` | Harness FileSystem statt eigenem generischem OS MCP für kompatible Dateioperationen nutzen. Nur explizit erlaubte Tools registrieren; Scope none/read/write, Ausschlüsse, Dateitypen, Limitierung, Pfadprüfungen und Diff-Approvals erhalten. Native Tool-Namen direkt übernehmen; fehlende Operationen minimal ergänzen. Keine Shell und kein automatisches Coder-Bundle. | 04–05 |
| 07 | **Native Planning and phase orchestration** · `feature/v1.2-planning` | Harness Planning gemeinsam mit nativen Agent-Runs nutzen; PlanMode auf Eignung für die bisherige separate Phase prüfen. Read-only-Toolset, bisherige Fragen-/Planübergabe und Abbruchsemantik erhalten. Gemeinsamen Phasenablauf, Budgets und Config-Schalter definieren, gegebenenfalls mit Pydantic Graph statt eigener komplexer Zustandsmaschine. | 05–06 |
| 08 | **Native Knowledge agents and retrieval backends** · `feature/v1.2-knowledge` | OKF-Retrieval-Loop auf einen nativen Agent mit beschränktem MCP-Toolset und typisierter Selection umstellen. Chroma-/SQLite-Vector-/Hybrid-Pfade ebenfalls über dieselbe fachliche Knowledge-Schnittstelle integrieren. Bestehende Root-, Navigations-, Selection-Token- und Reentry-Regeln einschließlich required/best-effort erhalten. | 04, 07 |
| 09 | **Image extraction and evidence lifecycle** · `feature/v1.2-image-evidence` | Native multimodale Eingaben, strukturierte Extraktions- und Validator-Runs, typisierte Evidences und vorhandene Source-Referenzen verbinden. Separate konfigurierbare Bildextraktions- und Evidence-Validation-Phase, kein Werkzeugzugriff im Validator, keine dauerhafte Wiederübertragung roher Bilder gemäß v1.1-Baseline. Keine eigene generische JSON-Parsing-/Retry-Engine mehr. | 05, 07–08 |
| 10 | **Harness Skills and controlled runtime bindings** · `feature/v1.2-skills` | Native Skill-Erkennung, Aktivierung und Ressourcenfunktionen nutzen, soweit kompatibel. Bestehende Skill-Auswahl pro Konfiguration, Projekt, Flow und Sub-Run, Ressourcenbegrenzung sowie funktionsartige Skill-Tool-Bindings erhalten. Skript- und generierte Codeausführung nur über die bestehende administrative Runtime-Freigabe; keine native Host-Ausführung freischalten. | 04, 06 |
| 11 | **Native sandbox backend integration** · `feature/v1.2-sandbox` | Offizielle lokale Docker-/Container-Workspace-Funktionalität auf Gleichwertigkeit prüfen und soweit möglich übernehmen. Admin-Runtime-Mapping, Image-ID, Offline-Modus, expliziten Datenimport/-export, Ressourcenlimits und Cleanup durchsetzen. Falls das native Backend nicht die nötige Isolation bietet, nur den gehärteten Executor/Backend-Teil behalten; Tool-Orchestrierung bleibt nativ. | 04, 06, 10 |
| 12 | **Harness SubAgents and bounded delegation** · `feature/v1.2-subagents` | Harness-Subagents für die bisherige Sub-Run-Funktion nutzen. Child-Agenten explizit mit eingeschränkten Toolsets, aktiven Skills, gemeinsamen Budgets und Evidence-Handoff erzeugen. Keine rekursive Delegation oder Rechtevererbung, die dem Child zusätzliche Befugnisse gibt. A2A-Delegation weiterhin nur an zugelassene externe Peers. | 07–11 |
| 13 | **Public interface parity and application integration** · `feature/v1.2-interface-parity` | CLI, Web UI, SDK, AG-UI, A2A-Client/-Server und gesamte Flow-Semantik mit neuer Engine Ende-zu-Ende prüfen. Approval-Interrupt/Resume, Artifact- und Data-Tools, Dateikontext, Webkontext, Telemetry/Audit, Step-Policies, Checkpoint/Resume, foreach, Modell-/Skill-Overrides und Output-Validatoren absichern. Bestandsflows und Beispiele im utils-Repository, namensbasierte SDK-Aufrufe, Prompt-/Skill-Tool-Referenzen sowie Tool- und Approval-Konfigurationen auf den neuen Katalog umstellen. Änderungen dokumentieren, ohne UI oder übrige API neu zu gestalten. | 05–12 |
| 14 | **Engine cutover, cleanup and release candidate** · `feature/v1.2-engine-cutover` | Neue Engine zum einzigen produktiven Pfad machen; Legacy-Loop, doppelte Provider-, Parsing-, Dispatch- und Zustandslogik sowie temporäre Schalter entfernen. Alte Tool-Namensreferenzen aus produktiver Konfiguration, Dokumentation und Beispielen entfernen; keine Legacy-Aliase. Architektur- und Admin-Dokumentation inklusive Migrationsanleitung aktualisieren, vollständige Tests/Integrationstests, Sicherheitsprüfung, Dependency-Audit und SBOM für die tatsächliche Release-Konfiguration durchführen. RC erstellen und anschließend getrennte Antwortqualitätsbewertung ermöglichen. | 01–13 |

## 5. Besondere Architekturentscheidungen

### 5.1 Native bedeutet nicht vorkonfiguriertes Komplett-Harness

Die Agent Factory komponiert nur geprüfte Einzelkomponenten. `Coder` wird nicht als fertiger Agent übernommen, da es unter anderem Shell-Funktionalität mitbringt. Provider-native Tools, tool-loadende Capabilities, Code Mode und andere Ausführungsmöglichkeiten bleiben standardmäßig unregistriert, sofern sie nicht ausdrücklich durch eine bestehende Produktfunktion gedeckt und abgesichert sind.

Die Admin-Policy wird vor der Zusammensetzung ausgewertet. Das effektive Toolset ergibt sich aus der Schnittmenge von System-Policy, Workspace-Recht, Phase, Flow-Schritt, Session und Skill/Sub-Run-Freigaben. Die Ausführungsprüfung ist zusätzlich zu dieser Filterung verpflichtend.

### 5.2 Bewusste Migration der Tool-Namen

Die v1.2.0 übernimmt bei Standardkomponenten deren native Tool-Namen und erforderliche native Argument-Schemas. Eigene fachliche Tools erhalten eindeutige, passende Namen; bestehende externe MCP-Tools werden nur dort umbenannt bzw. namespaced, wo die native Integration dies erfordert. Es gibt keine Kompatibilitäts-Aliase für frühere Tool-Namen.

- Jeder betroffene Sub-PR erfasst die konkreten alten und neuen Tool-Identitäten anhand der tatsächlich gepinnten Version. Die abschließende Migration erfolgt in PR 13 (einschließlich cli-agent-utils, Flow-Dateien, SDK-Aufrufen, Prompts und Beispielen).
- Tool-Namensbezüge in Flow-Policies, `approve_tools`, CLI-Preapprovals, Admin-Tool-Allowlisten/Auto-Approvals sowie gegebenenfalls MCP-Contract-Hashes werden gezielt geprüft und migriert. Eine alte Freigabe darf nicht automatisch zusätzliche oder semantisch veränderte Berechtigungen gewähren. Unaufgelöste alte Namensbezüge müssen restriktiv behandelt werden; geänderte Tool-Verträge erfordern ggf. erneute administrative Freigabe.
- Contract-Tests verwenden die neuen Namen. Die Prüfungen der tatsächlichen Ausführung, Grenzen, Budgets und Approval-Semantik bleiben unverändert. Unbekannte bzw. nicht freigegebene alte Namen müssen weiterhin abgewiesen werden.
- Eine kurze Alt-Neu-Tool-Liste und ein Migrationsabschnitt dokumentieren die bewusst akzeptierte Breaking Change. Die übrigen funktionalen Verträge bleiben unverändert.

### 5.3 FileSystem: möglichst viel Standard statt neuem OS MCP

Die native Capability besitzt eine Tool-Allowlist, Scope-Grenze, Pfadfilter, Lesemodus und Events für Dateiänderungen. Deshalb ist sie der bevorzugte Ersatz. Folgende Abweichungen sind ausdrücklich zu schließen:

- Sensitive Dateien (z. B. .env, .git, Schlüssel, aktive Config und Logs) müssen wie bisher gegen unzulässiges Lesen **und** Schreiben geschützt werden; native Read-only-Defaults sind nicht ausreichend.
- Absolute Pfade, Traversal, Symlinks/Junctions/Reparse Points, Hardlinks, Race-Situationen, Dateiinhalte und Größenlimits anhand des bisherigen Sicherheitsvertrags prüfen. Ein lokales Root-Verzeichnis allein ist keine OS-Sandbox.
- `read_file` darf nicht unkontrolliert Bild-/PDF-/Video-Binärdaten an das Modell weiterreichen. Die bestehende PDF-Text- und Vision-Policy bleibt maßgeblich.
- Vor Änderungen bestehende Approval-/Diff-Regeln und Flow-Pfadgrenzen erhalten. Die nativen FileSystem-Tool-Namen (z. B. `read_file`, `write_file`, `list_directory`, `search_files`) und erforderlichen nativen Schemas verwenden, statt z. B. `os__read_file` nachzubilden. Fachliche Funktion und Sicherheitsregeln bleiben erhalten. Bestandsflows werden entsprechend angepasst.
- Kein allgemeines Terminal. Native interne Dateisuche darf ausschließlich kontrollierte Operationen ausführen und keine frei formulierten Kommandos entgegennehmen.

Native Operationen bevorzugen, vorhandene Sicherheitsprüfungen am passenden Backend oder Ausführungshook zentral ergänzen. Kopieren/Löschen und sonstige tatsächlich fehlende Semantik können als kleine Tools bestehen bleiben. Keine vollständige Kopie des bisherigen OS MCP in einer Custom Capability.

### 5.4 Sandboxen: kontrollierte Ausführung statt allgemeiner Shell

Docker/Podman oder andere native Workspace-Backends sind Kandidaten, keine automatisch freigegebenen Alternativen zum aktuellen Backend. Ein Wechsel ist nur zulässig, wenn das gewählte lokale Backend folgende Eigenschaften mindestens gleichwertig erfüllt:

- explizite Admin-Freigabe und festes Runtime-/Skill-Mapping, gepinnte lokale Images; keine automatischen Pulls, Builds oder Installationen;
- kein Zugriff auf Host-Workspace-Mounts, Host-Secrets, Docker-Socket oder beliebige Host-Pfade aus dem Container; ausschließlich kontrollierter Input-/Output-Transfer;
- offline als Standard; generierter Code immer offline; Netzwerk nur für entsprechend freigegebene installierte Skills mit bisherigem Approval;
- keine model-gesteuerten Container-Optionen, Ressourcenlimits, Images, URLs oder Executables; deterministisches Cleanup, Timeouts und Limits;
- kein Fallback auf den Host und unveränderte Einschränkungen pro Phase, Flow und Sub-Run.

Eine aktivierte Bridge-Netzwerkfreigabe bleibt ausdrücklich kein Zielhost-Allowlisting; vorhandene externe Egress-Kontrollen bleiben erforderlich. Ein Monty-/Code-Mode-Sandboxmodell ist nicht ohne weiteren Nachweis gleichwertig zu unserer mehrsprachigen Container-Ausführung.

### 5.5 Planning, Knowledge und Evidence

Planning/PlanMode sind Bausteine für einen Plan, aber nicht automatisch eine separate Planning Phase. Deshalb bleiben eine explizite Phasengrenze und die bisherigen Phasenkontrakte maßgeblich. Knowledge, Main und Evidence Validation laufen mit ihren jeweiligen erlaubten Tools; kein generischer Subagent übernimmt unbeschränkt die Tools des Hauptagenten.

OKF wird nicht neu implementiert: Der bestehende MCP-Server bleibt die fachliche Repository-Schnittstelle, das Retrieval übernimmt der native Agent. Run-lokale Navigationsreferenzen, Auswahl bereits gelesener Konzepte, gemeinsames Reentry-Budget und untrusted Knowledge Context werden deterministisch validiert. Der bestehende, separat gewählte read-only OKF-Root bleibt unabhängig vom OS-Workspace.

Evidences sind ein cli-agent-spezifischer fachlicher Vertrag. Pydantic-Modelle und native Output-Validatoren reduzieren generischen Validierungs- und Retry-Code, ersetzen aber nicht die vertrauenswürdige Source-Registry und deren Regeln.

## 6. Definition of Done pro Sub-PR

- [ ] Native Komponenten geprüft und bevorzugt; notwendige Abweichungen im PR begründet.
- [ ] Bestehende öffentliche Verträge abgesehen von der bewusst vorgesehenen Tool-Namens-/Schema-Migration beibehalten; betroffene Contract-Tests und passende Unit-/Integrationstests grün.
- [ ] Kein neuer Ausführungspfad um Admin-Policy, Approvals, Phasen-Scopes, Pfad- oder Netzwerkgrenzen herum.
- [ ] Negative Tests prüfen tatsächliche Nebenwirkungen, auch bei frei erfundenen Tool-Calls, direktem SDK-Zugriff, Approval-Resume und Delegation.
- [ ] Positive Tests prüfen erlaubte Aktionen; kein „grün“, das nur durch Deaktivierung aller Tools entsteht.
- [ ] Logging, Telemetry und Debug Trace respektieren die bisherige administrative Freigabe; keine neuen sensitiven Standard-Traces oder unkontrollierten Spill-Dateien.
- [ ] Keine durch die Migration verursachten Regressionen in der vollständigen Suite; bestehende Fehler separat nachvollziehen, nicht ignorieren.
- [ ] Entfernbare Legacy-Implementierung gelöscht oder explizit dem Cutover-PR zugeordnet.
- [ ] Doku aktualisiert, falls interne Architektur/Sicherheitsnachweise betroffen sind. Neue Tool-Namen, jeweilige Alt-Neu-Zuordnung und erforderliche Migration von Flows/namensbasierten Konfigurationen sind dokumentiert; übrige öffentliche Konfigurationen bleiben gültig.

### Release-Gates

| Gate | Kriterium |
|---|---|
| Compatibility | Engine-unabhängige Contract-Tests aus #369 einschließlich neuer Baseline-Fälle unter der neuen Engine ohne Aufweichung der fachlichen Assertions; lediglich neue native Tool-Identitäten und erforderliche native Schemas gezielt in Fixtures und Namensprüfungen übernehmen. |
| Security | Normale und optimierte Python-Läufe, Windows/Linux, echte adversarielle Tool- und Sandbox-Integrationstests; Sicherheitsgrenzen und Residualrisiken dokumentiert |
| Public interfaces | CLI, Web UI, SDK, AG-UI, A2A und migrierte utils-Flows funktional kompatibel; explizite Tool-Namens-/Schema-Migration dokumentiert, keine weiteren ungeplanten Config-/API-/Checkpoint-Änderungen. |
| CI & Dependencies | Vollständige bestehende CI-Matrix und Coverage-Gate (85 %), Lockfile, bestehendes Dependency-Audit, SBOM und Release-/Security-Evidence |
| Maintainability | Kein produktiver alter Agent Loop und keine Legacy-Tool-Aliase; native Komponenten statt doppelter generischer Logik; Codeabbau und verbleibende Eigenimplementierung nachvollziehbar |
| Quality | Separate Bewertung durch den Projektverantwortlichen mit repräsentativen Aufgaben; nicht durch deterministische Contract-Tests ersetzbar |

Bei einer Änderung der internen Modell-Wire-Protokolle (z. B. native Output-Tools statt JSON-Text) oder der bewusst freigegebenen Tool-Namens-/Schema-Migration dürfen Testfixtures und explizite Tool-Namensprüfungen auf die neue Engine angepasst werden, **nicht** die fachlichen Sicherheitsassertions, die Berechtigungen oder das erwartete Ausführungsergebnis. Fehlende native Gleichwertigkeit führt zu einem kleinen geprüften Adapter bzw. zum bewussten Beibehalten der betroffenen Sicherheitsimplementierung, nicht zu einem allgemeinen Fallback.

## 7. Offene Punkte und Entscheidung nach den Spikes

- Welche Core-/Harness-Version ist zum Implementierungszeitpunkt stabil und mit der vorhandenen Python-/Provider-Matrix kompatibel? Versionen pinnen; keinen unbestätigten 1.0-Release voraussetzen.
- Unterstützen native Model-/MCP-Clients die notwendige Injektion sicherer HTTP-Transporte ohne Implementierungsduplikat?
- Wie weit decken FileSystem und native Workspace-Backends die konkrete Windows-/Linux- und Sandbox-Semantik ab?
- Wie lassen sich Planning, SubAgents und Skills nativ einsetzen, ohne bisherige Read-only-, Scope-, Approval- und Budgetregeln aufzuweichen?
- Wie viel eigener Code kann real entfallen? Nach jedem Integrationsschritt Entscheidung dokumentieren; keine pauschale LOC-Zielzahl vorgeben.

## 8. Referenzen

- cli-agent: [Contract-Tests PR #369](https://github.com/sHuewe/cli-agent/pull/369)
- cli-agent: [bestehende Architektur](https://github.com/sHuewe/cli-agent/blob/release/v1.1.0/docs/architecture.md), [Workspace OS MCP](https://github.com/sHuewe/cli-agent/blob/release/v1.1.0/docs/mcp-os.md), [Sandbox Runtime](https://github.com/sHuewe/cli-agent/blob/release/v1.1.0/docs/sandbox.md), [OKF MCP](https://github.com/sHuewe/cli-agent/blob/release/v1.1.0/docs/mcp-okf.md), [Security Controls](https://github.com/sHuewe/cli-agent/blob/release/v1.1.0/docs/security-controls.md)
- [Pydantic AI Capabilities](https://github.com/pydantic/pydantic-ai/blob/main/docs/capabilities/overview.md) und [Harness](https://github.com/pydantic/pydantic-ai/blob/main/docs/harness/index.md)
- [Pydantic AI: Agent Runs](https://github.com/pydantic/pydantic-ai/blob/main/docs/agent.md), [Deferred Tools / Approvals](https://github.com/pydantic/pydantic-ai/blob/main/docs/deferred-tools.md)
- [Harness: FileSystem](https://github.com/pydantic/pydantic-ai/blob/main/docs/harness/filesystem.md), [Planning](https://github.com/pydantic/pydantic-ai/blob/main/docs/harness/planning.md), [Coder-Komposition](https://github.com/pydantic/pydantic-ai/blob/main/docs/harness/coder.md)
- [Pydantic-AI-Experiment](https://github.com/sHuewe/pydantic-ai-experimental)

Die nativen Bausteine sind dokumentierte Kandidaten, keine bereits verifizierte Kompatibilität mit cli-agent. Der Plan ist eine Reihenfolge für die Migration; die genaue API der zum Release gepinnten Version und die technische Sicherheitsgleichwertigkeit werden jeweils im betreffenden Sub-PR belegt.


## 6. Abschlussarbeiten nach dem produktiven Cutover

Die Architekturentscheidungen aus PR22 und die Vorbereitung von PR24/25
werden in [v1.2.0-secure-components.md](v1.2.0-secure-components.md)
dokumentiert. Native Erweiterungspunkte bleiben Bestandteil von cli-agent
und können in gewöhnlichen Pydantic-AI-Projekten verwendet werden; kein
separates Repository oder Paket. Die Gleichwertigkeitsprüfung hat Vorrang
vor einer bloßen Umstellung auf native Komponenten. Der Live-/Qualitäts-
und Sicherheitsnachweis, die CI-Gates, die separate Utils-Migration und
die explizite Release-Freigabe bleiben verbindlich.
