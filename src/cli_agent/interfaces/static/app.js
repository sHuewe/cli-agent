
(() => {
  "use strict";
  const i18n = window.cliAgentI18n;
  const t = (key, values) => i18n.t(key, values);
  const appTitle = document.documentElement.dataset.appTitle || "cli-agent";
  const composerPlaceholder = () => t("composer.placeholder", {name: appTitle});

  void i18n.ready.then(() => {

  const chat = document.getElementById("chat");
  const form = document.getElementById("composer");
  const prompt = document.getElementById("prompt");
  prompt.placeholder = composerPlaceholder();
  const send = document.getElementById("send");
  // Optional controls: existing custom composer templates may omit attachments.
  const attachmentPane = document.querySelector("#image-attachments");
  const imageFiles = document.querySelector("#image-files");
  const attachImages = document.querySelector("#attach-images");
  const imagePreviews = document.querySelector("#image-previews");
  const MAX_IMAGE_BYTES = 4 * 1024 * 1024;
  const MAX_HISTORY_IMAGE_BYTES = 8 * 1024 * 1024;
  let visionEnabled = false;
  let selectedImages = [];
  let readingImages = false;

  function imageElement(part) {
    if (!part || !["image/png", "image/jpeg"].includes(part.mime_type) ||
        typeof part.data !== "string" || !/^[A-Za-z0-9+/]+={0,2}$/.test(part.data)) return null;
    const image = document.createElement("img");
    image.className = "chat-attachment";
    image.alt = t("composer.attachedImage");
    try {
      const bytes = Uint8Array.from(atob(part.data), character => character.charCodeAt(0));
      const url = URL.createObjectURL(new Blob([bytes], {type: part.mime_type}));
      const release = () => URL.revokeObjectURL(url);
      image.addEventListener("load", release, {once: true});
      image.addEventListener("error", release, {once: true});
      image.src = url;
      return image;
    } catch (_error) {
      return null;
    }
  }

  function renderImagePreviews() {
    if (!imagePreviews || !attachmentPane) return;
    attachmentPane.hidden = !visionEnabled;
    imagePreviews.replaceChildren();
    selectedImages.forEach((part, index) => {
      const row = document.createElement("div");
      row.className = "image-preview";
      const image = imageElement(part);
      if (image) row.append(image);
      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "secondary";
      remove.textContent = t("composer.removeImage");
      remove.addEventListener("click", () => {
        if (busy || readingImages) return;
        selectedImages.splice(index, 1);
        renderImagePreviews();
      });
      row.append(remove);
      imagePreviews.append(row);
    });
    prompt.required = selectedImages.length === 0;
  }

  function clearImages() {
    selectedImages = [];
    if (imageFiles) imageFiles.value = "";
    renderImagePreviews();
  }

  async function addImages(files) {
    if (!attachmentPane || !visionEnabled || busy || readingImages || pendingCommand || !sessionId) return;
    readingImages = true;
    const activeSession = sessionId;
    try {
      if (files.length + selectedImages.length > 4) throw new Error(t("composer.imageLimit"));
      // Image budget applies to this message, not the entire conversation.
      let bytes = selectedImages.reduce((total, part) => total + part.size, 0);
      const attachments = [];
      for (const file of files) {
        if (!["image/png", "image/jpeg"].includes(file.type) || !file.size || file.size > MAX_IMAGE_BYTES) {
          throw new Error(t("composer.imageFormat"));
        }
        bytes += file.size;
        if (bytes > MAX_HISTORY_IMAGE_BYTES) throw new Error(t("composer.imageHistoryLimit"));
        const data = await new Promise((resolve, reject) => {
          const reader = new FileReader();
          reader.onerror = reject;
          reader.onload = () => resolve(String(reader.result).split(",", 2)[1]);
          reader.readAsDataURL(file);
        });
        attachments.push({mime_type: file.type, data, size: file.size});
      }
      if (sessionId === activeSession && visionEnabled && !busy) {
        selectedImages.push(...attachments);
        renderImagePreviews();
      }
    } catch (error) {
      showApiError(error);
    } finally {
      readingImages = false;
      if (imageFiles) imageFiles.value = "";
    }
  }

  if (attachImages && imageFiles) {
    attachImages.addEventListener("click", () => imageFiles.click());
    imageFiles.addEventListener("change", () => void addImages(Array.from(imageFiles.files || [])));
  }
  prompt.addEventListener("paste", event => {
    if (!attachmentPane || !visionEnabled || pendingCommand) return;
    const files = Array.from(event.clipboardData?.files || []).filter(file => file.type.startsWith("image/"));
    if (files.length) { event.preventDefault(); void addImages(files); }
  });
  form.addEventListener("dragover", event => {
    if (attachmentPane && visionEnabled && event.dataTransfer?.types.includes("Files")) event.preventDefault();
  });
  form.addEventListener("drop", event => {
    if (!attachmentPane || !visionEnabled || !event.dataTransfer?.files.length) return;
    event.preventDefault();
    void addImages(Array.from(event.dataTransfer.files));
  });
  const stopRun = document.getElementById("stop-run");
  // Generate these optional controls for existing custom UI templates too.
  const pausedActions = document.createElement("div");
  pausedActions.className = "paused-run-actions";
  pausedActions.hidden = true;
  const resumeRun = document.createElement("button");
  const endRun = document.createElement("button");
  resumeRun.type = endRun.type = "button";
  pausedActions.append(resumeRun, endRun);
  stopRun.insertAdjacentElement("afterend", pausedActions);
  const quit = document.getElementById("quit");
  // The API-backed UI supports multiple sessions; this only closes this tab's agent.
  // Button labels are rendered by Jinja and localized by i18n.js when
  // data-i18n is present. Do not override project-defined labels here.
  const newSessionButton = document.getElementById("new-session");
  const listSessionsButton = document.getElementById("list-sessions");
  const sessionsDialog = document.getElementById("sessions-dialog");
  const sessionsList = document.getElementById("sessions-list");
  const savedSessionsList = document.getElementById("saved-sessions-list");
  const closeSessionsButton = document.getElementById("close-sessions");
  const refreshSessionsButton = document.getElementById("refresh-sessions");
  const resetHistory = document.getElementById("reset-history");
  // Optional elements: older custom templates need not implement the editor.
  const editSystemPrompt = document.querySelector("#edit-system-prompt");
  const systemPromptDialog = document.querySelector("#system-prompt-dialog");
  const meta = document.getElementById("session-meta");
  const showWorkingContext = document.getElementById("show-working-context");
  const workingContextDialog = document.getElementById("working-context-dialog");
  const workingMessagesJson = document.getElementById("working-messages-json");
  const contextRestoredNote = document.getElementById("context-restored-note");
  const contextRunSelect = document.getElementById("context-run-select");
  const cleanupProcessingResult = document.getElementById("cleanup-processing-result");
  let currentContextPayload = null;
  let refreshEvidencePanel = () => {};
  let currentSessionMetadata = null;
  // Keep the visible connection state independent of cached session metadata.
  // Translation changes must never make a closed or disconnected tab look active.
  let sessionStatusKey = "connection.establishing";
  function renderSessionMeta() {
    if (sessionStatusKey === "session.meta" && currentSessionMetadata) {
      meta.textContent = t("session.meta", {
        ...currentSessionMetadata,
        servers: currentSessionMetadata.servers || t("session.noneMcp"),
        skills: currentSessionMetadata.activeSkills || t("session.noneSkills")
      }) + (currentSessionMetadata.otherSkills
        ? " · " + t("session.availableSkills", {skills: currentSessionMetadata.otherSkills})
        : "");
    } else {
      meta.textContent = t(sessionStatusKey);
    }
  }
  function updateSkillMetadata(payload) {
    if (!currentSessionMetadata || !Array.isArray(payload.active_skills)
        || !Array.isArray(payload.available_skills)) return;
    const active = new Set(payload.active_skills);
    currentSessionMetadata.activeSkills = payload.active_skills.join(", ");
    currentSessionMetadata.otherSkills = payload.available_skills
      .filter(name => !active.has(name)).join(", ");
    renderSessionMeta();
  }
  function setSessionStatus(key) {
    sessionStatusKey = key;
    renderSessionMeta();
  }
  renderSessionMeta();
  // Register before validating the browser token: even an invalid start link
  // must remain accurately translated when the user changes language.
  window.addEventListener("cli-agent-language-change", renderSessionMeta);
  function renderSelectedWorkingMessages() {
    if (!currentContextPayload) return;
    const selected = contextRunSelect.value;
    const subRun = (currentContextPayload.sub_runs || []).find(item => item.id === selected);
    const cleanupRun = (currentContextPayload.cleanup_runs || []).find(item => item.id === selected);
    const validationRun = (currentContextPayload.evidence_validation_runs || []).find(item => item.id === selected);
    const knowledgeRun = (currentContextPayload.knowledge_runs || []).find(item => item.id === selected);
    const planningRun = selected === "planning" ? currentContextPayload.planning_run : null;
    const run = planningRun || knowledgeRun || validationRun || cleanupRun || subRun;
    renderRunTools(run ? (run.tools || []) : (
      currentContextPayload.restored_preview || !currentContextPayload.messages?.length
        ? null : currentContextPayload.working_tools
    ), run ? run.tool_discovery : (
      currentContextPayload.restored_preview ? null : currentContextPayload.working_tool_discovery
    ));
    workingMessagesJson.textContent = JSON.stringify(knowledgeRun ? {
      messages: knowledgeRun.messages,
      tools: knowledgeRun.tools,
      response_schema: knowledgeRun.response_schema,
      last_response: knowledgeRun.last_response
    } : planningRun ? {
      messages: planningRun.messages,
      tools: planningRun.tools,
      last_response: planningRun.last_response,
      plan: planningRun.plan
    } : (run ? run.messages : currentContextPayload.messages), null, 2);
    contextRestoredNote.hidden = !(selected === "main" && currentContextPayload.restored_preview === true);
    cleanupProcessingResult.classList.toggle("hidden", !cleanupRun && !validationRun && !knowledgeRun && !planningRun);
    cleanupProcessingResult.classList.toggle("error", Boolean(cleanupRun &&
      ["invalid", "failed"].includes(cleanupRun.processing_result?.status)));
    if (planningRun) {
      cleanupProcessingResult.classList.toggle("error", ["failed", "interrupted"].includes(planningRun.status));
      cleanupProcessingResult.textContent = t("context.planningDetails", {
        status: planningRun.status, duration: planningRun.duration_ms ?? "–",
        count: planningRun.model_call_count, tools: planningRun.tool_calls,
        knowledge: planningRun.knowledge_calls ?? "–", error: planningRun.error_type || "–"
      }) + "\n" + t("context.knowledgeSnapshotNote");
      return;
    }
    if (knowledgeRun) {
      cleanupProcessingResult.classList.toggle("error", ["failed", "incomplete"].includes(knowledgeRun.status));
      cleanupProcessingResult.textContent = t("context.knowledgeDetails", {
        status: knowledgeRun.status, stage: knowledgeRun.stage,
        reason: knowledgeRun.reason || "–", duration: knowledgeRun.duration_ms ?? "–",
        count: knowledgeRun.model_call_count, modelStatus: knowledgeRun.model_request_status,
        modelDuration: knowledgeRun.model_duration_ms ?? "–",
        error: [knowledgeRun.error_type, ...(knowledgeRun.model_error_types || [])].filter(Boolean).join(" / ") || "–"
      }) + "\n" + t("context.knowledgeSnapshotNote");
      return;
    }
    if (validationRun) {
      const result = validationRun.processing_result || {};
      cleanupProcessingResult.classList.toggle("error", ["contradicted", "insufficient_sources", "technical_error"].includes(result.status));
      cleanupProcessingResult.textContent = t("validation.processing", {
        status: result.status || "?", attempt: validationRun.attempt,
        model: validationRun.model, duration: validationRun.duration_ms ?? "?",
        input: validationRun.usage?.input_tokens ?? "?", output: validationRun.usage?.output_tokens ?? "?",
        total: validationRun.usage?.total_tokens ?? "?", sources: (validationRun.source_refs || []).join(", ")
      }) + "\n" + (result.reason || result.error_type || "");
      return;
    }
    if (!cleanupRun) {
      cleanupProcessingResult.textContent = "";
      return;
    }
    const result = cleanupRun.processing_result || {};
    const labels = {
      running: t("cleanup.running"), cancelled: t("cleanup.cancelled"),
      applied: t("cleanup.applied"), unchanged: t("cleanup.unchanged"),
      invalid: t("cleanup.invalid"), failed: t("cleanup.failed")
    };
    const bytesBefore = Number(result.bytes_before ?? 0);
    const bytesAfter = Number(result.bytes_after ?? 0);
    const lines = [
      t("cleanup.processing", {status: labels[result.status] || String(result.status || t("cleanup.unknown"))}),
      t("cleanup.evidences", {before: result.evidences_before ?? "?", after: result.evidences_after ?? "?"}),
      t("cleanup.size", {before: bytesBefore, after: bytesAfter}),
      t("cleanup.changes", {removed: result.removed ?? 0, updated: result.updated ?? 0, merged: result.merged ?? 0})
    ];
    if (result.error) lines.push(t("cleanup.error", {error: String(result.error)}));
    cleanupProcessingResult.textContent = lines.join("\n");
  }
  contextRunSelect.addEventListener("change", () => {
    renderSelectedWorkingMessages();
    refreshEvidencePanel();
  });
  const workingToolsList = document.getElementById("working-tools-list");
  // Older custom templates might only contain the session settings list.
  let runToolsList = document.getElementById("run-tools-list");
  if (!runToolsList) {
    runToolsList = document.createElement("div");
    runToolsList.className = "state-list";
    const runHeading = document.createElement("h3");
    runHeading.dataset.i18n = "context.runTools";
    runHeading.textContent = t("context.runTools");
    const sessionHeading = document.createElement("h3");
    sessionHeading.dataset.i18n = "context.sessionTools";
    sessionHeading.textContent = t("context.sessionTools");
    workingToolsList.before(runHeading, runToolsList, sessionHeading);
  }
  const workingContextsList = document.getElementById("working-contexts-list");
  const okfState = document.getElementById("okf-state");
  const refreshWorkingContext = document.getElementById("refresh-working-context");
  const closeWorkingContext = document.getElementById("close-working-context");
  const contextTabMessages = document.getElementById("context-tab-messages");
  const contextTabTools = document.getElementById("context-tab-tools");
  const contextTabContexts = document.getElementById("context-tab-contexts");
  const contextTabEvidences = document.getElementById("context-tab-evidences");
  const contextPanelEvidences = document.getElementById("context-panel-evidences");
  const contextPanelMessages = document.getElementById("context-panel-messages");
  const contextPanelTools = document.getElementById("context-panel-tools");
  const contextPanelContexts = document.getElementById("context-panel-contexts");
  const commandButtons = Array.from(
    document.querySelectorAll("button[data-command]")
  );
  const cancelCommand = document.getElementById("cancel-command");
  const approval = document.getElementById("approval");
  const approvalTool = document.getElementById("approval-tool");
  const approvalArguments = document.getElementById("approval-arguments");
  const approvalDiffSection = document.getElementById("approval-diff-section");
  const approvalDiff = document.getElementById("approval-diff");
  const approvalWarning = document.getElementById("approval-warning");

  let socket = null;
  let pausedInterruptId = null;
  let pauseRequestPending = false;
  let pauseSubmitting = false;
  let pendingApprovalId = null;
  let pendingApprovalToolCallId = null;
  let approvalSubmitting = false;
  let pendingCommand = null;
  let busy = false;
  let activeToolGroup = null;

  const COMMANDS = {
    tokens: {
      argument: false,
      display: "tokens"
    },
    clear_web_context: {
      argument: false,
      display: "clear_web_context"
    },
    add_web_context: {
      argument: true,
      display: "add_web_context",
      question: "commands.webQuestion",
      placeholder: "https://…"
    },
    enable: {
      argument: true,
      display: "enable",
      question: "commands.enableQuestion",
      placeholder: "commands.serverPlaceholder"
    },
    disable: {
      argument: true,
      display: "disable",
      question: "commands.disableQuestion",
      placeholder: "commands.serverPlaceholder"
    }
  };

  function addMessage(kind, content, renderedHtml = null, images = []) {
    const element = document.createElement("div");
    element.className = "message " + kind;
    if (kind === "assistant" && typeof renderedHtml === "string") {
      element.innerHTML = renderedHtml;
    } else {
      element.textContent = content;
    }
    if (kind === "user") {
      for (const part of images) {
        const image = imageElement(part);
        if (image) element.append(image);
      }
    }
    chat.appendChild(element);
    element.scrollIntoView({ block: "end", behavior: "smooth" });
  }

  function toolGroup() {
    if (activeToolGroup) return activeToolGroup;
    const details = document.createElement("details");
    details.className = "tool-call-group";
    details.open = true;
    const summary = document.createElement("summary");
    summary.textContent = t("tools.group", {count: 0});
    const list = document.createElement("div");
    list.className = "tool-call-list";
    details.append(summary, list);
    chat.appendChild(details);
    activeToolGroup = {details, summary, list, calls: new Map(), rows: new Map(), visibleCount: 0};
    return activeToolGroup;
  }

  // Presentation settings only: never replace canonical event names or IDs.
  // An exact configured entry wins over the shipped labels/default visibility.
  let toolDisplaySettings = {};

  function setToolDisplaySettings(settings) {
    toolDisplaySettings = settings && typeof settings === "object" && !Array.isArray(settings)
      ? settings : {};
  }
  const defaultHiddenTools = new Set(["final_result"]);

  function toolDisplayRule(name) {
    return Object.hasOwn(toolDisplaySettings, name) ? toolDisplaySettings[name] : undefined;
  }

  function toolDisplayName(name) {
    const rule = toolDisplayRule(name);
    if (typeof rule === "string") return rule;
    const locale = document.documentElement?.lang || "en";
    if (rule && typeof rule === "object" && Object.hasOwn(rule, locale)) {
      return rule[locale];
    }
    const key = "toolNames." + name;
    const label = t(key);
    if (label !== key) return label;
    const a2a = /^a2a__([a-z][a-z0-9_-]{0,39})__ask$/.exec(name);
    if (a2a) return t("tools.a2aAsk", {agent: a2a[1]});
    const skill = /^skill__([a-z0-9_]+?)__(.+)$/.exec(name);
    if (skill) {
      return t("tools.skillTool", {skill: skill[1], tool: skill[2]});
    }
    return name || t("tools.unknown");
  }

  function refreshToolNames(group) {
    for (const name of group.querySelectorAll(".tool-call-name")) {
      name.textContent = toolDisplayName(name.dataset.toolName || "");
    }
  }

  function toolDisplayHidden(name) {
    const rule = toolDisplayRule(name);
    return rule === false || (rule === undefined && defaultHiddenTools.has(name));
  }

  function refreshToolGroup(group) {
    group.details.hidden = group.visibleCount === 0;
    group.summary.textContent = t("tools.group", {count: group.visibleCount});
  }

  // Keep hidden rows tracked by ID so later results cannot lose an artifact.
  // Valid publication buttons are always visible, even for a hidden tool.
  function showToolRowForArtifact(group, id) {
    const row = group.rows.get(String(id || ""));
    if (row?.hidden) {
      row.hidden = false;
      group.visibleCount++;
      refreshToolGroup(group);
    }
  }

  function toolStarted(event) {
    const id = String(event.toolCallId || "");
    if (!id) return;
    const group = toolGroup();
    // Approval resumes and SSE reconnects may replay an already shown ID.
    if (group.calls.has(id)) return;
    const row = document.createElement("div");
    row.className = "tool-call-row";
    const name = document.createElement("span");
    name.className = "tool-call-name";
    const technicalName = String(event.toolCallName || "");
    name.dataset.toolName = technicalName;
    name.textContent = toolDisplayName(technicalName);
    // Keep the genuine name available without changing the LLM Context.
    name.title = technicalName;
    row.hidden = toolDisplayHidden(technicalName);
    const status = document.createElement("span");
    status.className = "tool-call-status";
    status.dataset.state = "running";
    status.dataset.toolName = technicalName;
    status.textContent = t("tools.running");
    row.append(name, status);
    group.list.appendChild(row);
    group.calls.set(id, status);
    group.rows.set(id, row);
    if (!row.hidden) group.visibleCount++;
    refreshToolGroup(group);
  }

  function setToolStatus(id, state) {
    const status = activeToolGroup?.calls.get(String(id || ""));
    if (!status) return;
    const labels = {
      running: "tools.running", success: "tools.success", error: "tools.error",
      denied: "tools.denied", approval: "tools.approval", finished: "tools.finished"
    };
    const normalized = Object.hasOwn(labels, state) ? state : "finished";
    status.dataset.state = normalized;
    status.textContent = t(labels[normalized]);
  }

  function renderChromaSearchSummary(event) {
    // Only the built-in vector tool may surface a strictly bounded summary.
    // Never render raw tool result contents, record IDs or source chunks.
    const status = activeToolGroup?.calls.get(String(event.toolCallId || ""));
    if (!status || status.dataset.toolName !== "vector__knowledge_search" ||
        typeof event.content !== "string") return false;
    let value;
    try {
      value = JSON.parse(event.content);
    } catch (_error) {
      return false;
    }
    if (!value || typeof value !== "object" || Array.isArray(value) ||
        Object.keys(value).sort().join(",") !== "collection,initial,matches,status" ||
        value.status !== "success" ||
        !Number.isInteger(value.matches) || value.matches < 0 || value.matches > 20 ||
        typeof value.collection !== "string" || value.collection.length < 1 ||
        value.collection.length > 128 ||
        !/^[A-Za-z0-9_.-]{1,128}$/.test(value.collection) ||
        typeof value.initial !== "boolean") return false;

    const row = status.parentElement;
    if (!row) return false;
    let summary = row.querySelector(".tool-call-summary");
    if (!summary) {
      summary = document.createElement("span");
      summary.className = "tool-call-summary";
      row.appendChild(summary);
    }
    summary.dataset.vectorMatches = String(value.matches);
    summary.dataset.vectorCollection = value.collection;
    summary.dataset.vectorInitial = String(value.initial);
    summary.textContent = t("vector.summary", {count: value.matches, collection: value.collection,
      phase: t(value.initial ? "vector.initial" : "vector.next")});
    setToolStatus(event.toolCallId, "success");
    return true;
  }

  function renderPublishedDocuments(event) {
    // A publication result is an AG-UI ContentPart array, not a status
    // string. Render only same-origin, server-issued artifact endpoints.
    if (!Array.isArray(event.content)) return false;
    const status = activeToolGroup?.calls.get(String(event.toolCallId || ""));
    const row = status?.parentElement;
    if (!row) return false;
    let published = false;
    for (const part of event.content) {
      if (part?.type !== "document" || part.source?.type !== "url") continue;
      const url = part.source.value;
      const filename = part.metadata?.filename;
      if (typeof url !== "string" ||
          !/^\/threads\/~[A-Za-z0-9_-]+\/artifacts\/[a-f0-9]{32}$/.test(url) ||
          typeof filename !== "string" ||
          !/^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/.test(filename)) continue;
      published = true;
      // Reconnected event streams can replay the result: show one button.
      if (status.dataset.downloadUrl === url) continue;
      status.dataset.downloadUrl = url;
      const button = document.createElement("button");
      button.type = "button";
      button.className = "secondary artifact-download";
      button.textContent = t("download.button", {filename});
      button.dataset.downloadFilename = filename;
      button.addEventListener("click", async () => {
        button.disabled = true;
        try {
          // The normal API helper supplies the browser bearer token and the
          // current tab lease; direct links cannot access this endpoint.
          const response = await api(url);
          const blob = await response.blob();
          const objectUrl = URL.createObjectURL(blob);
          try {
            const link = document.createElement("a");
            link.href = objectUrl;
            link.download = filename;
            document.body.appendChild(link);
            link.click();
            link.remove();
          } finally {
            // Revoking immediately can cancel a browser's pending download.
            setTimeout(() => URL.revokeObjectURL(objectUrl), 60000);
          }
        } catch (error) {
          addMessage("error", t("download.failed", {error: String(error?.message || error)}));
        } finally {
          button.disabled = false;
        }
      });
      row.appendChild(button);
    }
    if (published) {
      showToolRowForArtifact(activeToolGroup, event.toolCallId);
      setToolStatus(event.toolCallId, "success");
    }
    return published;
  }

  function finishPendingTools(state) {
    if (!activeToolGroup) return;
    for (const [id, status] of activeToolGroup.calls) {
      if (status.dataset.state === "running") setToolStatus(id, state);
    }
  }

  function setBusy(value) {
    busy = Boolean(value);
    if (!busy) {
      pausedInterruptId = null;
      pauseRequestPending = false;
    }
    const disconnected = !sessionId;
    prompt.disabled = busy;
    if (attachImages) attachImages.disabled = busy || disconnected || Boolean(pendingCommand);
    send.disabled = busy || disconnected;
    const paused = Boolean(pausedInterruptId);
    const canStopRun = busy && Boolean(runId) && !paused;
    send.hidden = canStopRun || paused;
    stopRun.hidden = !canStopRun;
    stopRun.disabled = disconnected || !runId || pauseRequestPending;
    stopRun.textContent = t(pauseRequestPending ? "composer.pausing" : "composer.stop");
    pausedActions.hidden = !paused;
    resumeRun.textContent = t("composer.resume");
    endRun.textContent = t("composer.endRun");
    resumeRun.disabled = endRun.disabled = disconnected || pauseSubmitting;
    showWorkingContext.disabled = disconnected;
    resetHistory.disabled = busy || disconnected;
    if (editSystemPrompt) editSystemPrompt.disabled = busy || disconnected || !systemPromptDialog;
    quit.disabled = busy || disconnected;

    for (const button of commandButtons) {
      button.disabled = busy || disconnected;
    }
    for (const button of document.querySelectorAll("button[data-runtime-toggle]")) {
      const permanentlyDisabled =
        button.dataset.permanentlyDisabled === "true";
      button.disabled = busy || disconnected || permanentlyDisabled;
    }
    cancelCommand.disabled = busy || disconnected;
    if (!busy) {
      prompt.focus();
    }
  }

  function resetPendingCommand() {
    pendingCommand = null;
    prompt.placeholder = composerPlaceholder();
    cancelCommand.classList.add("hidden");
  }

  function sendCommand(name, argument = null) {
    if (busy || !sessionId) {
      return;
    }
    socket.send(JSON.stringify({
      type: "command",
      command: name,
      argument
    }));
    setBusy(true);
  }

  function beginCommand(name) {
    clearImages();
    const spec = COMMANDS[name];
    if (!spec) {
      return;
    }
    if (!spec.argument) {
      resetPendingCommand();
      addMessage("user", spec.display);
      sendCommand(name);
      return;
    }
    pendingCommand = name;
    prompt.placeholder = spec.placeholder === "https://…" ? spec.placeholder : t(spec.placeholder);
    cancelCommand.classList.remove("hidden");
    addMessage("system", t(spec.question));
    prompt.focus();
  }

  function setContextTab(tab) {
    const showMessages = tab === "messages";
    const showTools = tab === "tools";
    const showContexts = tab === "contexts";
    const showEvidences = tab === "evidences";
    contextTabMessages.classList.toggle("active", showMessages);
    contextTabTools.classList.toggle("active", showTools);
    contextTabContexts.classList.toggle("active", showContexts);
    contextTabMessages.setAttribute("aria-selected", String(showMessages));
    contextTabTools.setAttribute("aria-selected", String(showTools));
    contextTabContexts.setAttribute("aria-selected", String(showContexts));
    contextPanelMessages.classList.toggle("hidden", !showMessages);
    contextPanelTools.classList.toggle("hidden", !showTools);
    contextPanelContexts.classList.toggle("hidden", !showContexts);
    contextTabEvidences?.classList.toggle("active", showEvidences);
    contextTabEvidences?.setAttribute("aria-selected", String(showEvidences));
    contextPanelEvidences?.classList.toggle("hidden", !showEvidences);
    refreshEvidencePanel();
  }

  function stateToggleButton(label, enabled, onClick, disabled = false) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = enabled ? "secondary" : "";
    button.dataset.toggleEnabled = String(enabled);
    button.textContent = t(enabled ? "toggle.disable" : "toggle.enable");
    button.title = label;
    button.dataset.runtimeToggle = "true";
    button.dataset.permanentlyDisabled = String(Boolean(disabled));
    const disconnected = !sessionId;
    button.disabled = Boolean(disabled) || busy || disconnected;
    button.addEventListener("click", onClick);
    return button;
  }

  function appendToolDefinition(container, definition) {
    const details = document.createElement("details");
    details.className = "tool-definition";
    const summary = document.createElement("summary");
    summary.textContent = t("context.toolDefinition");
    const pre = document.createElement("pre");
    pre.textContent = JSON.stringify(definition, null, 2);
    details.append(summary, pre);
    container.append(details);
  }

  function toolVisibilityMap(discovery) {
    const result = new Map();
    for (const name of discovery?.direct || []) result.set(name, "direct");
    for (const name of discovery?.activated || []) result.set(name, "activated");
    for (const tool of discovery?.deferred || []) result.set(tool.name, "deferred");
    return result;
  }

  function appendToolVisibility(container, visibility) {
    const keys = {direct: "context.toolDirect", activated: "context.toolActivated",
      deferred: "context.toolDeferred"};
    if (!Object.hasOwn(keys, visibility)) return;
    const status = document.createElement("span");
    status.className = "tool-visibility tool-visibility-" + visibility;
    status.textContent = t(keys[visibility]);
    container.append(status);
  }

  function renderRunTools(definitions, discovery) {
    runToolsList.replaceChildren();
    const deferred = Array.isArray(discovery?.deferred) ? discovery.deferred : [];
    if (!Array.isArray(definitions) || (!definitions.length && !deferred.length)) {
      const empty = document.createElement("div");
      empty.className = "meta";
      empty.textContent = t(Array.isArray(definitions) ? "context.noTools" : "context.noModelRequest");
      runToolsList.appendChild(empty);
      return;
    }
    const visibility = toolVisibilityMap(discovery);
    const offered = new Set();
    for (const definition of definitions) {
      const row = document.createElement("div");
      row.className = "state-row";
      const name = document.createElement("div");
      name.className = "state-name";
      name.textContent = String(definition.function?.name || definition.name || definition.type || "");
      offered.add(name.textContent);
      const description = document.createElement("div");
      description.className = "state-description";
      description.textContent = String(definition.function?.description || definition.description || "");
      appendToolVisibility(description, visibility.get(name.textContent));
      appendToolDefinition(description, definition);
      row.append(name, description);
      runToolsList.appendChild(row);
    }
    // Catalogue-only rows deliberately have no JSON schema: it was not sent.
    for (const tool of deferred) {
      if (offered.has(tool.name)) continue;
      const row = document.createElement("div");
      row.className = "state-row";
      const name = document.createElement("div");
      name.className = "state-name";
      name.textContent = String(tool.name || "");
      const description = document.createElement("div");
      description.className = "state-description";
      description.textContent = String(tool.description || "");
      appendToolVisibility(description, "deferred");
      row.append(name, description);
      runToolsList.appendChild(row);
    }
  }

  function currentToolRows(states, definitions, discovery) {
    if (!Array.isArray(definitions)) return states;
    const byName = new Map(states.map(tool => [tool.name, tool]));
    const visibility = toolVisibilityMap(discovery);
    const rows = [];
    for (const definition of definitions) {
      const name = definition.function?.name;
      if (!name) continue;
      const state = byName.get(name);
      byName.delete(name);
      rows.push({...state, name, description: definition.function.description,
        definition, visibility: visibility.get(name), controllable: Boolean(state), enabled: state ? state.enabled : true});
    }
    // Retain unavailable/disabled session controls so they can be re-enabled.
    for (const state of byName.values()) rows.push({...state, notOffered: true});
    return rows;
  }

  function renderTools(tools) {
    workingToolsList.replaceChildren();
    if (!tools.length) {
      const empty = document.createElement("div");
      empty.className = "meta";
      empty.textContent = t("context.noTools");
      workingToolsList.appendChild(empty);
      return;
    }
    for (const tool of tools) {
      const row = document.createElement("div");
      row.className = "state-row";
      const name = document.createElement("div");
      name.className = "state-name";
      name.textContent = String(tool.name || "");
      const description = document.createElement("div");
      description.className = "state-description";
      description.textContent = String(tool.description || "");
      appendToolVisibility(description, tool.visibility);
      if (tool.definition) appendToolDefinition(description, tool.definition);
      if (tool.notOffered) {
        const status = document.createElement("div");
        status.className = "meta";
        status.textContent = t("context.notOffered");
        description.append(status);
      }
      if (tool.controllable === false) {
        const status = document.createElement("div");
        status.className = "meta";
        status.textContent = t("context.toolReadOnly");
        row.append(name, description, status);
        workingToolsList.appendChild(row);
        continue;
      }
      const serverEnabled = tool.server_enabled !== false;
      const enabled = Boolean(tool.enabled);
      const button = stateToggleButton(
        name.textContent,
        enabled,
        () => socket.send(JSON.stringify({
          type: "tool_toggle",
          name: tool.name,
          enabled: !enabled
        })),
        !serverEnabled
      );
      if (!serverEnabled) {
        button.title = t("toggle.mcpDisabled");
      }
      row.append(name, description, button);
      workingToolsList.appendChild(row);
    }
  }

  function renderContexts(contexts, okf) {
    workingContextsList.replaceChildren();
    okfState.replaceChildren();

    if (okf && okf.configured) {
      const row = document.createElement("div");
      row.className = "state-row";
      const name = document.createElement("div");
      name.className = "state-name";
      name.textContent = "OKF Knowledge";
      const description = document.createElement("div");
      description.className = "state-description";
      description.textContent = okf.available
        ? t("context.okfReady")
        : t("context.okfUnavailable");
      const enabled = Boolean(okf.enabled);
      const button = stateToggleButton(
        "OKF Knowledge",
        enabled,
        () => socket.send(JSON.stringify({
          type: "okf_toggle",
          enabled: !enabled
        }))
      );
      row.append(name, description, button);
      okfState.appendChild(row);
    }

    if (!contexts.length) {
      const empty = document.createElement("div");
      empty.className = "meta";
      empty.textContent = t("context.noContexts");
      workingContextsList.appendChild(empty);
      return;
    }

    for (const context of contexts) {
      const row = document.createElement("div");
      row.className = "state-row";
      const heading = document.createElement("div");
      const name = document.createElement("div");
      name.className = "state-name";
      name.textContent = String(context.label || context.source || "");
      const source = document.createElement("div");
      source.className = "state-source";
      source.textContent = t(context.kind === "file" ? "context.fileSource" : "context.webSource",
        {source: String(context.source || "")});
      heading.append(name, source);

      const body = document.createElement("div");
      body.className = "state-description";
      const content = document.createElement("div");
      content.className = "state-content";
      content.textContent = String(context.content || "");
      body.appendChild(content);

      const enabled = Boolean(context.enabled);
      const button = stateToggleButton(
        name.textContent,
        enabled,
        () => socket.send(JSON.stringify({
          type: "context_toggle",
          id: context.id,
          enabled: !enabled
        }))
      );
      row.append(heading, body, button);
      workingContextsList.appendChild(row);
    }
  }

  function requestWorkingContext() {
    if (!sessionId) {
      const message = t("context.inactive");
      workingMessagesJson.textContent = message;
      workingToolsList.textContent = message;
      workingContextsList.textContent = message;
      return;
    }
    socket.send(JSON.stringify({ type: "working_context" }));
  }

  function tokenFromFragment() {
    const params = new URLSearchParams(window.location.hash.slice(1));
    const value = params.get("token");
    try {
      if (value) window.sessionStorage.setItem("cli-agent-browser-token", value);
      return value || window.sessionStorage.getItem("cli-agent-browser-token");
    } catch (_error) { return value; }
  }

  const entryTicket = new URLSearchParams(window.location.hash.slice(1)).get("ticket");
  let token = tokenFromFragment();
  const tokenDialog = document.getElementById("browser-token-dialog");
  const tokenForm = document.getElementById("browser-token-form");
  const tokenInput = document.getElementById("browser-token-input");
  const tokenSubmit = document.getElementById("browser-token-submit");
  const tokenError = document.getElementById("browser-token-error");

  // Keep the rest of the UI inert until the browser has authenticated.
  tokenDialog.addEventListener("cancel", event => event.preventDefault());
  function requestBrowserToken(rejected = false) {
    setSessionStatus("error.invalidLink");
    tokenError.hidden = !rejected;
    tokenInput.value = "";
    tokenInput.disabled = false;
    tokenSubmit.disabled = false;
    if (!tokenDialog.open) tokenDialog.showModal();
    tokenInput.focus();
    return new Promise(resolve => {
      function submit(event) {
        event.preventDefault();
        const value = tokenInput.value.trim();
        if (!value) return;
        tokenForm.removeEventListener("submit", submit);
        tokenInput.value = "";
        tokenInput.disabled = true;
        tokenSubmit.disabled = true;
        resolve(value);
      }
      tokenForm.addEventListener("submit", submit);
    });
  }

  // In-process API transport; no WebSocket or direct agent calls.
  // Remove any entry-link token and ticket from the URL immediately.
  window.history.replaceState(null, "", window.location.pathname + window.location.search);
  let reconnectAttempts = 0;
  let sessionId = null;
  let leaseToken = null; // Page-instance secret, deliberately NOT in sessionStorage.
  let runId = null;
  let aguiMessages = [];
  let streamController = null;
  const socketBridge = {
    readyState: WebSocket.OPEN,
    send(data) {
      let msg;
      try { msg = JSON.parse(data); }
      catch (_error) { return; }
      void dispatchAction(msg).catch(showApiError);
    }
  };
  socket = socketBridge;

  async function api(path, method = "GET", body = undefined, controller = null) {
    const headers = {
      Authorization: "Bearer " + token,
      "X-Cli-Agent-Browser": "1"
    };
    if (body !== undefined) headers["Content-Type"] = "application/json";
    if (path === "/ag-ui") headers["Accept"] = "text/event-stream";
    if (leaseToken) headers["X-Cli-Agent-Lease"] = leaseToken;
    // Browsers set Origin themselves for POST/PATCH; it is a forbidden header.
    const response = await fetch(path, {
      method, headers, body: body === undefined ? undefined : JSON.stringify(body),
      cache: "no-store", credentials: "omit", signal: controller?.signal
    });
    if (!response.ok) {
      const error = await response.json().catch(() => ({}));
      const failure = new Error(error.error || "HTTP " + response.status);
      failure.status = response.status;
      throw failure;
    }
    return response;
  }

  function emit(payload) {
    processServerMessage({ data: JSON.stringify(payload) });
  }

  function showApiError(error) {
    addMessage("error", String(error?.message || error));
    setBusy(false);
  }

  async function updateContext() {
    const resp = await api("/sessions/" + sessionId + "/working-context");
    const body = await resp.json();
    emit({ type: "working_context", ...body });
  }

  function dismissApproval() {
    pendingApprovalId = null;
    pendingApprovalToolCallId = null;
    if (approval.open) approval.close();
  }

  async function renderAnswer(text) {
    // Markdown rendering is optional: a large answer (> the JSON/render
    // request limit), a renderer failure, or a transient HTTP error must not
    // hide a successfully completed agent response. The caller renders
    // a null result using textContent, never unsanitized innerHTML.
    try {
      const rendered = await (await api("/ui/render", "POST", {text})).json();
      return typeof rendered.html === "string" ? rendered.html : null;
    } catch (_error) {
      return null;
    }
  }

  async function watchRun(activeRun, response = null) {
    // Normal runs use only AG-UI's canonical POST/SSE response. The
    // historical GET stream is used solely for reconnecting a pre-existing
    // in-flight run after a browser reload (AG-UI has no SSE resumption).
    const res = response || await api(
      "/ui/reconnect/" + sessionId + "/" + activeRun
    );
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    let answer = "";
    let finished = false;
    let interrupted = false;
    try {
      while (!finished) {
        const next = await reader.read();
        if (next.done) break;
        buffer += decoder.decode(next.value, {stream: true});
        let pos;
        while ((pos = buffer.indexOf("\n\n")) !== -1) {
          const block = buffer.slice(0, pos);
          buffer = buffer.slice(pos + 2);
          const data = block.split("\n").filter(line => line.startsWith("data:"))
            .map(line => line.slice(5).trimStart()).join("\n");
          if (!data) continue;
          const event = JSON.parse(data);
          if (event.type === "TEXT_MESSAGE_CONTENT") answer += String(event.delta || "");
          else if (event.type === "TOOL_CALL_START") toolStarted(event);
          else if (event.type === "TOOL_CALL_RESULT") {
            // Document ContentParts need a separate authenticated download UI;
            // raw MCP results are never displayed as text.
            if (Array.isArray(event.content)) {
              if (!renderPublishedDocuments(event)) setToolStatus(event.toolCallId, "finished");
            } else if (!renderChromaSearchSummary(event)) {
              setToolStatus(event.toolCallId, String(event.content || "").toLowerCase());
            }
          } else if (event.type === "CUSTOM") {
            if (event.name === "approval_required") emit({type: "approval_required", ...event.value});
            if (event.name === "mcp_user_message") emit({type: "mcp_user_message", ...event.value});
            if (event.name === "skill_status") updateSkillMetadata(event.value || {});
            if (event.name === "output_error") emit({type: "error", content: event.value?.message});
          } else if (event.type === "RUN_ERROR") {
            dismissApproval();
            finishPendingTools("error");
            emit({type: "error", content: String(event.message || t("error.runFailed"))});
            finished = true;
          } else if (event.type === "RUN_FINISHED") {
            finished = true;
            if (event.outcome?.type === "interrupt") {
              interrupted = true;
              const item = event.outcome.interrupts?.[0];
              if (item?.reason === "user_pause") {
                emit({type: "run_paused", id: item.id});
              } else if (item) {
                setToolStatus(item.toolCallId, "approval");
                const extra = item.metadata?.["cli-agent"] || {};
                emit({
                  type: "approval_required",
                  id: item.id,
                  tool: item.message || t("approval.fallback"),
                  ...extra,
                  toolCallId: item.toolCallId
                });
              }
            } else {
              dismissApproval();
              finishPendingTools("finished");
            }
          }
        }
      }
      if (answer) {
        aguiMessages.push({id: crypto.randomUUID(), role: "assistant", content: answer});
        emit({type: "answer", content: answer, html: await renderAnswer(answer)});
      }
      if (!finished) throw new Error(t("error.streamEnded"));
    } catch (error) {
      finishPendingTools("error");
      throw error;
    } finally {
      if (!interrupted) dismissApproval();
      reader.releaseLock();
      runId = null;
      emit({type: "busy", value: interrupted});
    }
  }

  // The server accepts at most 512 messages and 1 MiB of request JSON.
  // Keep a safety margin for envelope fields and UTF-8 string escaping.
  const MAX_SYNCED_MESSAGES = 480;
  const MAX_SYNCED_REQUEST_BYTES = 800000;
  const jsonEncoder = new TextEncoder();

  function compactAguiHistory(input) {
    const messages = input.messages;
    const utf8Bytes = value => jsonEncoder.encode(JSON.stringify(value)).length;
    // Compute the serialized request size once. Each removed array item
    // contributes its serialized UTF-8 bytes plus exactly one comma, as the
    // latest conversation turn is always retained. Avoid repeatedly encoding
    // the complete history (quadratic cost on slower Windows runners).
    let bytes = utf8Bytes(input);
    let start = 0;
    const lastUser = messages.findLastIndex(item => item.role === "user");
    const requestLimit = messages.some(item => Array.isArray(item.content) && item.content.some(part => part.type === "image")) ? 12 * 1024 * 1024 - 65536 : MAX_SYNCED_REQUEST_BYTES;
    // Remove *whole* prior conversation turns. Never discard the newest
    // user turn or an in-progress tool/approval exchange to make room.
    while ((messages.length - start > MAX_SYNCED_MESSAGES ||
            bytes > requestLimit) &&
           messages.length - start > 1) {
      if (lastUser <= start) break;
      let next = start + 1;
      while (next < lastUser && messages[next].role !== "user") next += 1;
      for (let index = start; index < next; index += 1) {
        bytes -= utf8Bytes(messages[index]) + 1;
      }
      start = next;
    }
    if (messages.length - start > MAX_SYNCED_MESSAGES ||
        bytes > requestLimit) {
      throw new Error(
        t("error.messageTooLarge")
      );
    }
    return messages.slice(start);
  }

  // Keep the wire transcript below the server limits of 512 messages
  // and 1 MiB JSON. The visible chat transcript is independent and stays
  // intact. Keep recent complete turns; never silently truncate a message.
  const MAX_WIRE_MESSAGES = 240;
  const MAX_WIRE_BYTES = 400 * 1024;
  function boundAguiMessages() {
    const encoder = new TextEncoder();
    let start = Math.max(0, aguiMessages.length - MAX_WIRE_MESSAGES);
    let bytes = 0;
    const wireLimit = aguiMessages.some(item => Array.isArray(item.content) && item.content.some(part => part.type === "image")) ? 12 * 1024 * 1024 - 65536 : MAX_WIRE_BYTES;
    for (let index = aguiMessages.length - 1; index >= start; index -= 1) {
      bytes += encoder.encode(JSON.stringify(aguiMessages[index])).length + 1;
      if (bytes > wireLimit) {
        start = index + 1;
        break;
      }
    }
    // The latest user message cannot be discarded: the agent must either
    // receive the whole request or return a clear size error.
    if (start >= aguiMessages.length) {
      throw new Error(t("error.lastMessageTooLarge"));
    }
    aguiMessages = aguiMessages.slice(start);
    // Avoid sending an orphaned tool result or assistant reply as the
    // earliest retained conversation turn after the truncation.
    while (aguiMessages.length > 1 && aguiMessages[0].role !== "user") {
      aguiMessages.shift();
    }
    return aguiMessages;
  }

  function aguiInput(resume = undefined) {
    const result = {
      threadId: sessionId,
      runId: crypto.randomUUID(),
      protocolVersion: "1.0",
      messages: boundAguiMessages()
    };
    if (resume) result.resume = resume;
    result.messages = compactAguiHistory(result);
    return result;
  }

  async function dispatchAction(msg) {
    if (!sessionId) return;
    const base = "/sessions/" + sessionId;
    if (msg.type === "pause_run") {
      if (!runId || pauseRequestPending) return;
      const activeRun = runId;
      pauseRequestPending = true;
      setBusy(true);
      try {
        await api("/ag-ui", "POST", {action: "pause", threadId: sessionId, runId: activeRun});
      } catch (error) {
        if (runId === activeRun) {
          pauseRequestPending = false;
          addMessage("error", String(error?.message || error));
          setBusy(true);
        }
      }
      return;
    }
    if (msg.type === "pause_response") {
      if (!pausedInterruptId || pauseSubmitting) return;
      const id = pausedInterruptId;
      pauseSubmitting = true;
      setBusy(true);
      try {
        const input = aguiInput([msg.resume
          ? {interruptId: id, status: "resolved", payload: {}}
          : {interruptId: id, status: "cancelled"}]);
        const response = await api("/ag-ui", "POST", input);
        aguiMessages = input.messages;
        pausedInterruptId = null;
        runId = input.runId;
        setBusy(true);
        // The next interruption can occur while this stream is open.
        pauseSubmitting = false;
        await watchRun(runId, response);
      } catch (error) {
        if (pausedInterruptId === id) {
          addMessage("error", String(error?.message || error));
          return;
        }
        throw error;
      } finally {
        if (pausedInterruptId === id) {
          pauseSubmitting = false;
          setBusy(true);
        }
      }
      return;
    }
    if (msg.type === "message") {
      if (typeof msg.content !== "string") throw new Error(t("error.invalidPrompt"));
      if (!msg.images?.length && ["exit", "quit"].includes(msg.content.trim().toLowerCase())) {
        await deleteUnusedSession(sessionId);
        if (sessionId) setBusy(false);
        return;
      }
      // The server retains bounded originals separately; never resend old pixels.
      aguiMessages = aguiMessages.map(message => message.role === "user" &&
        Array.isArray(message.content) && message.content.some(part => part.type === "image")
        ? {...message, content: message.content.filter(part => part.type === "text").map(part => part.text).join("\n")}
        : message);
      const content = msg.images?.length
        ? [{type: "text", text: msg.content}, ...msg.images.map(part => ({
            type: "image", source: {type: "data", mimeType: part.mime_type, value: part.data}
          }))]
        : msg.content;
      aguiMessages.push({id: crypto.randomUUID(), role: "user", content});
      let response;
      let input;
      try {
        input = aguiInput();
        response = await api("/ag-ui", "POST", input);
      } catch (error) {
        // A rejected run never started: do not retain an unprocessed user
        // message as if it were part of the authoritative conversation.
        aguiMessages.pop();
        throw error;
      }
      aguiMessages = input.messages;
      runId = input.runId;
      setBusy(true);
      await watchRun(runId, response);
      return;
    }
    if (msg.type === "command") {
      const spec = COMMANDS[msg.command];
      if (!spec || (spec.argument && typeof msg.argument !== "string") ||
          (!spec.argument && msg.argument != null && msg.argument !== "")) {
        throw new Error(t("error.invalidCommand"));
      }
      const result = await (await api("/ui/command", "POST", {
        session_id: sessionId, command: msg.command,
        argument: msg.argument == null ? null : msg.argument
      })).json();
      const answer = String(result.answer || "");
      emit({type: "answer", content: answer, html: await renderAnswer(answer)});
      emit({type: "busy", value: false});
      return;
    }
    if (msg.type === "working_context") return updateContext();
    if (msg.type === "reset_history") {
      await api(base + "/reset", "POST", {});
      aguiMessages = [];
      emit({type:"history_reset"});
      return updateContext();
    }
    if (msg.type === "tool_toggle" || msg.type === "context_toggle" || msg.type === "okf_toggle") {
      let patch;
      if (msg.type === "tool_toggle") patch = {tools: {[msg.name]: msg.enabled}};
      if (msg.type === "context_toggle") patch = {contexts: {[msg.id]: msg.enabled}};
      if (msg.type === "okf_toggle") patch = {okf: msg.enabled};
      await api(base + "/context", "PATCH", patch);
      return updateContext();
    }
    if (msg.type === "approval_response") {
      if (msg.id !== pendingApprovalId || approvalSubmitting) return;
      approvalSubmitting = true;
      const buttons = approval.querySelectorAll("button[data-decision]");
      for (const button of buttons) button.disabled = true;
      try {
        const input = aguiInput([{
          interruptId: msg.id,
          status: "resolved",
          payload: {
            approved: msg.decision === "yes" || msg.decision === "session",
            rememberForSession: msg.decision === "session"
          }
        }]);
        // An interrupted run still occupies its server-side approval slot.
        // Resume may be rejected (e.g. HTTP 429) before the server accepts it.
        // Keep the dialog and interrupt ID intact until the POST succeeds.
        const response = await api("/ag-ui", "POST", input);
        aguiMessages = input.messages;
        // Resumed interrupt IDs intentionally have no new TOOL_CALL_START event.
        // Only update the row after the server accepts the resume request.
        setToolStatus(pendingApprovalToolCallId,
          msg.decision === "yes" || msg.decision === "session" ? "running" : "denied");
        dismissApproval();
        runId = input.runId;
        setBusy(true);
        await watchRun(runId, response);
      } catch (error) {
        if (pendingApprovalId === msg.id) {
          addMessage("error", String(error?.message || error));
          setBusy(true);
          return;
        }
        throw error;
      } finally {
        approvalSubmitting = false;
        for (const button of buttons) button.disabled = false;
      }
      return;
    }
  }

  function processServerMessage(event) {
    let payload;
    try {
      payload = JSON.parse(event.data);
    } catch (_error) {
      addMessage("error", t("error.invalidServerResponse"));
      return;
    }

    if (payload.type === "session") {
      reconnectAttempts = 0;
      const servers = Array.isArray(payload.mcp_servers)
        ? payload.mcp_servers.join(", ")
        : "";
      currentSessionMetadata = {workspace: payload.workspace, model: payload.model, servers};
      updateSkillMetadata(payload);
      setSessionStatus("session.meta");
      for (const message of payload.initial_messages || []) {
        addMessage("system", String(message));
      }
      return;
    }
    if (payload.type === "busy") {
      setBusy(payload.value);
      return;
    }
    if (payload.type === "answer") {
      addMessage(
        "assistant",
        String(payload.content || ""),
        typeof payload.html === "string" ? payload.html : null
      );
      return;
    }
    if (payload.type === "error") {
      addMessage("error", String(payload.content || t("error.unknown")));
      return;
    }
    if (payload.type === "mcp_user_message") {
      const source = String(payload.source || "").trim();
      const content = String(payload.content || "");
      addMessage(
        "mcp-user",
        source ? "MCP (" + source + ")\n" + content : content
      );
      return;
    }
    if (payload.type === "working_context") {
      updateSkillMetadata(payload);
      const messages = Array.isArray(payload.messages) ? payload.messages : [];
      const tools = Array.isArray(payload.tools) ? payload.tools : [];
      const contexts = Array.isArray(payload.contexts) ? payload.contexts : [];
      currentContextPayload = payload;
      const previous = contextRunSelect.value;
      contextRunSelect.replaceChildren();
      contextRunSelect.add(new Option(t("context.mainRun"), "main"));
      if (payload.planning_run) {
        contextRunSelect.add(new Option(t("context.planningRun", {status: payload.planning_run.status}), "planning"));
      }
      for (const run of (Array.isArray(payload.knowledge_runs) ? payload.knowledge_runs : [])) {
        const label = run.origin === "planning"
          ? t("context.knowledgePlanning", {backend: run.backend, number: run.reentry_number, status: run.status})
          : run.origin === "reentry"
          ? t("context.knowledgeReentry", {backend: run.backend, number: run.reentry_number, status: run.status})
          : t("context.knowledgeInitial", {backend: run.backend, status: run.status});
        contextRunSelect.add(new Option(label, run.id));
      }
      for (const run of (Array.isArray(payload.sub_runs) ? payload.sub_runs : [])) {
        contextRunSelect.add(new Option(t("context.subRun", {task: run.task.slice(0, 75)}), run.id));
      }
      for (const run of (Array.isArray(payload.cleanup_runs) ? payload.cleanup_runs : [])) {
        const cause = t(run.trigger === "plan_changed" ? "context.planChanged" : "context.toolLimit");
        contextRunSelect.add(new Option(t("context.cleanupRun", {number: String(run.id).replace(/^cleanup-/, ""), cause}), run.id));
      }
      for (const run of (Array.isArray(payload.evidence_validation_runs) ? payload.evidence_validation_runs : [])) {
        contextRunSelect.add(new Option(t("context.validationRun", {evidence: run.evidence_id, attempt: run.attempt, status: run.processing_result?.status || "?"}), run.id));
      }
      const knowledgeRuns = Array.isArray(payload.knowledge_runs) ? payload.knowledge_runs : [];
      const latestKnowledge = knowledgeRuns[knowledgeRuns.length - 1];
      // If the initial retrieval failed before a main loop was reached, open
      // the relevant diagnostic instead of showing an empty main context.
      const latestPreparation = latestKnowledge || payload.planning_run;
      const preferred = previous === "main" && !messages.length && latestPreparation
        ? latestPreparation.id : previous;
      contextRunSelect.value = [...contextRunSelect.options].some(o => o.value === preferred) ? preferred : "main";
      renderSelectedWorkingMessages();
      const sessionToolsNote = document.getElementById("session-tools-note");
      if (sessionToolsNote) {
        const key = Array.isArray(payload.current_tools)
          ? (payload.current_tool_discovery ? "context.sessionToolsDiscoveryNote" : "context.sessionToolsNote")
          : "context.sessionToolsUnavailable";
        sessionToolsNote.dataset.i18n = key;
        sessionToolsNote.textContent = t(key);
      }
      renderTools(currentToolRows(tools, payload.current_tools, payload.current_tool_discovery));
      renderContexts(contexts, payload.okf || {});
      refreshEvidencePanel();
      return;
    }
    if (payload.type === "history_reset") {
      resetPendingCommand();
      chat.replaceChildren();
      activeToolGroup = null;
      addMessage("system", t("history.wasReset"));
      return;
    }
    if (payload.type === "run_paused") {
      pausedInterruptId = String(payload.id);
      pauseRequestPending = false;
      setBusy(true);
      return;
    }
    if (payload.type === "approval_required") {
      pendingApprovalId = String(payload.id);
      pendingApprovalToolCallId = String(payload.toolCallId || "");
      approvalTool.textContent = String(payload.tool || "");
      approvalArguments.textContent = String(payload.arguments || "{}");
      approvalDiffSection.classList.toggle("hidden", typeof payload.diff !== "string");
      approvalDiff.replaceChildren();
      if (typeof payload.diff === "string") {
        for (const line of payload.diff.split("\n")) {
          const span = document.createElement("span");
          span.textContent = line + "\n";
          if (line.startsWith("+") && !line.startsWith("+++")) span.style.color = "#288a42";
          if (line.startsWith("-") && !line.startsWith("---")) span.style.color = "#d24747";
          approvalDiff.append(span);
        }
      }
      approvalWarning.classList.toggle("hidden", !payload.diff_error);
      approvalWarning.textContent = String(payload.diff_error || "");
      for (const button of approval.querySelectorAll('button[data-decision="yes"], button[data-decision="session"]')) {
        button.disabled = !!payload.diff_blocked;
      }
      approval.showModal();
      return;
    }
  }

  function sessionLink(ticket) {
    return window.location.origin + "/#token=" +
      encodeURIComponent(token) + "&ticket=" + encodeURIComponent(ticket);
  }

  function openTicketInTab(ticket, tab) {
    tab.opener = null;
    tab.location.replace(sessionLink(ticket));
  }

  async function createNewTab() {
    // Open synchronously in the click handler; otherwise popup blockers
    // might reject it after waiting for the API response.
    const tab = window.open("about:blank", "_blank");
    if (!tab) {
      addMessage("error", t("error.popupBlocked"));
      return;
    }
    try {
      const response = await (await api("/ui/sessions", "POST", {})).json();
      openTicketInTab(response.ticket, tab);
      if (sessionsDialog.open) await refreshSessions();
    } catch (error) {
      tab.close();
      showApiError(error);
    }
  }

  async function openExistingSession(sid) {
    const tab = window.open("about:blank", "_blank");
    if (!tab) {
      addMessage("error", t("error.popupBlocked"));
      return;
    }
    try {
      const response = await (
        await api("/ui/sessions/" + encodeURIComponent(sid) + "/ticket", "POST", {})
      ).json();
      openTicketInTab(response.ticket, tab);
      await refreshSessions();
    } catch (error) {
      tab.close();
      showApiError(error);
    }
  }

  async function deleteUnusedSession(sid) {
    if (!window.confirm(t("session.confirmEnd"))) return;
    await api("/ui/sessions/" + encodeURIComponent(sid), "DELETE");
    if (sid === sessionId) {
      // Only the current agent worker was removed, not the API server.
      // Do not clear the browser access token; it is also used for other tabs.
      sessionId = null;
      leaseToken = null;
      runId = null;
      aguiMessages = [];
      dismissApproval();
      resetPendingCommand();
      if (heartbeat !== null) {
        window.clearInterval(heartbeat);
        heartbeat = null;
      }
      try { window.sessionStorage.removeItem("cli-agent-session-id"); }
      catch (_error) {}
      chat.replaceChildren();
      setSessionStatus("session.ended");
      setBusy(true);
    }
    await refreshSessions();
  }

  async function saveCurrentSession() {
    if (!sessionId || busy) return;
    const name = window.prompt(t("saved.namePrompt"), t("saved.defaultName"));
    if (name === null || !name.trim()) return;
    try {
      await api("/ui/saved-sessions", "POST", {session_id: sessionId, name: name.trim()});
      await refreshSessions();
    } catch (error) { showApiError(error); }
  }

  async function loadSavedSession(id) {
    const tab = window.open("about:blank", "_blank");
    if (!tab) { addMessage("error", t("error.popupBlocked")); return; }
    try {
      const result = await (await api("/ui/saved-sessions/" + encodeURIComponent(id) + "/load", "POST", {})).json();
      openTicketInTab(result.ticket, tab);
      await refreshSessions();
    } catch (error) { tab.close(); showApiError(error); }
  }

  async function deleteSavedSession(id) {
    if (!window.confirm(t("saved.confirmDelete"))) return;
    await api("/ui/saved-sessions/" + encodeURIComponent(id), "DELETE");
    await refreshSessions();
  }

  async function refreshSessions() {
    const result = await (await api("/ui/sessions")).json();
    sessionsList.replaceChildren();
    savedSessionsList.replaceChildren();
    for (const item of result.sessions) {
      const row = document.createElement("div");
      row.className = "state-row";
      const name = document.createElement("div");
      name.className = "state-name";
      const current = item.session_id === sessionId;
      const executing = item.busy && !item.approval_pending;
      name.textContent = item.session_id.slice(0, 12) +
        " · " + t(current ? "session.currentTab" : item.occupied ? "session.occupied" : "session.available");
      const actions = document.createElement("div");
      const open = document.createElement("button");
      open.type = "button";
      open.className = "secondary";
      open.textContent = t("session.open");
      open.disabled = item.occupied || executing;
      open.addEventListener("click", () => { void openExistingSession(item.session_id); });
      const close = document.createElement("button");
      close.type = "button";
      close.className = "secondary";
      close.textContent = t("session.close");
      close.disabled = (item.occupied && !current) || executing;
      close.addEventListener("click", () => {
        void deleteUnusedSession(item.session_id).catch(showApiError);
      });
      if (current) {
        const save = document.createElement("button");
        save.type = "button";
        save.className = "secondary";
        save.textContent = t("saved.save");
        save.disabled = executing || busy;
        save.addEventListener("click", () => { void saveCurrentSession(); });
        actions.append(save);
      }
      actions.append(open, close);
      row.append(name, actions);
      sessionsList.appendChild(row);
    }
    const saved = await (await api("/ui/saved-sessions")).json();
    for (const item of saved.sessions) {
      const row = document.createElement("div");
      row.className = "state-row";
      const name = document.createElement("div");
      name.className = "state-name";
      name.textContent = item.name + " · " + new Date(item.saved_at).toLocaleString();
      const actions = document.createElement("div");
      const load = document.createElement("button");
      load.type = "button";
      load.className = "secondary";
      load.textContent = t("saved.load");
      load.addEventListener("click", () => { void loadSavedSession(item.id); });
      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "secondary";
      remove.textContent = t("saved.delete");
      remove.addEventListener("click", () => { void deleteSavedSession(item.id).catch(showApiError); });
      actions.append(load, remove);
      row.append(name, actions);
      savedSessionsList.appendChild(row);
    }
  }

  let heartbeat = null;
  function startHeartbeat() {
    if (heartbeat !== null) window.clearInterval(heartbeat);
    heartbeat = window.setInterval(async () => {
      if (!sessionId || !leaseToken) return;
      try {
        await api("/ui/heartbeat", "POST", {session_id: sessionId});
      } catch (_error) {
        leaseToken = null;
        sessionId = null;
        setBusy(true);
        setSessionStatus("session.bindingLost");
      }
    }, 8000);
  }

  window.addEventListener("pagehide", () => {
    if (!leaseToken || !sessionId) return;
    void fetch("/ui/release", {
      method: "POST",
      headers: {
        "Authorization": "Bearer " + token,
        "X-Cli-Agent-Browser": "1",
        "X-Cli-Agent-Lease": leaseToken,
        "Content-Type": "application/json"
      },
      body: JSON.stringify({session_id: sessionId}),
      credentials: "omit",
      cache: "no-store",
      keepalive: true
    }).catch(() => {});
  });

  async function bootstrap() {
    const ticket = entryTicket;
    let previous = null;
    try { previous = window.sessionStorage.getItem("cli-agent-session-id"); }
    catch (_error) {}
    window.history.replaceState(null, "", window.location.pathname + window.location.search);
    try {
      if (!token) token = await requestBrowserToken();
      let response;
      let attempt = 0;
      while (true) {
        const payload = ticket ? {ticket} : (previous ? {session_id: previous} : {});
        try {
          response = await (await api("/ui/bootstrap", "POST", payload)).json();
          break;
        } catch (error) {
          if (error.status === 401 || error.status === 403) {
            // Authentication failures do not reach the session registry.
            // A restarted server may also invalidate the old session ID.
            try {
              window.sessionStorage.removeItem("cli-agent-browser-token");
              window.sessionStorage.removeItem("cli-agent-session-id");
            } catch (_error) {}
            previous = null;
            token = await requestBrowserToken(true);
            attempt = 0;
            continue;
          }
          // pagehide release on reload is asynchronous. Allow a short handoff
          // interval, but NEVER steal an active lease from another tab.
          if (ticket || !String(error.message).includes("bereits in einem anderen Tab")
                     || attempt >= 5) throw error;
          attempt += 1;
          await new Promise(resolve => window.setTimeout(resolve, 300));
        }
      }
      try { window.sessionStorage.setItem("cli-agent-browser-token", token); }
      catch (_error) {}
      if (tokenDialog.open) tokenDialog.close();
      sessionId = response.session_id;
      setToolDisplaySettings(response.tool_display);
      visionEnabled = response.vision_enabled === true;
      const evidenceButton = contextTabEvidences;
      if (evidenceButton) evidenceButton.hidden =
        response.evidence_enabled !== true || evidenceButton.dataset.configured !== "true";
      clearImages();
      leaseToken = response.lease;
      aguiMessages = Array.isArray(response.agui_messages)
        ? response.agui_messages : [];
      try { window.sessionStorage.setItem("cli-agent-session-id", sessionId); }
      catch (_error) {}
      chat.replaceChildren();
      activeToolGroup = null;
      emit({type: "session", ...response});
      for (const message of response.history || []) {
        if (message.role === "assistant") {
          // Render only server-sanitized Markdown; never inject model HTML.
          const content = String(message.content || "");
          addMessage("assistant", content, await renderAnswer(content));
        } else if (message.role === "user") {
          addMessage("user", String(message.content || ""), null, message.images || []);
        }
      }
      if (response.pending_interrupt) {
        const item = response.pending_interrupt;
        if (item.reason === "user_pause") {
          emit({type: "run_paused", id: item.id});
        } else {
          // Built-in approval interrupts carry the exact technical name
          // within their existing human-readable message. Do not relabel
          // the approval dialog itself or change the AG-UI wire format.
          const approvedTool = /^Approval required for (.+)\.$/.exec(item.message || "");
          toolStarted({toolCallId: item.toolCallId, toolCallName: approvedTool?.[1] || item.message});
          setToolStatus(item.toolCallId, "approval");
          emit({
            type: "approval_required", id: item.id,
            tool: item.message || t("approval.fallback"),
            ...(item.metadata?.["cli-agent"] || {}),
            toolCallId: item.toolCallId
          });
        }
        emit({type: "busy", value: true});
      } else if (response.active_run) {
        runId = response.active_run;
        emit({type: "busy", value: true});
        void watchRun(runId).catch(showApiError);
      } else {
        emit({type: "busy", value: false});
      }
      startHeartbeat();
    } catch (error) {
      if (tokenDialog.open) tokenDialog.close();
      setSessionStatus("session.openFailed");
      showApiError(error);
    }
  }
  window.addEventListener("cli-agent-language-change", () => {
    if (!pendingCommand) {
      prompt.placeholder = composerPlaceholder();
    } else {
      const spec = COMMANDS[pendingCommand];
      prompt.placeholder = spec.placeholder === "https://…" ? spec.placeholder : t(spec.placeholder);
    }
    for (const group of chat.querySelectorAll(".tool-call-group")) {
      const count = group.querySelectorAll(".tool-call-row:not([hidden])").length;
      refreshToolNames(group);
      const summary = group.querySelector("summary");
      if (summary) summary.textContent = t("tools.group", {count});
      for (const status of group.querySelectorAll(".tool-call-status")) {
        const state = status.dataset.state || "finished";
        const keys = {
          running: "tools.running", success: "tools.success", error: "tools.error",
          denied: "tools.denied", approval: "tools.approval", finished: "tools.finished"
        };
        status.textContent = t(keys[state] || "tools.finished");
      }
      for (const summary of group.querySelectorAll(".tool-call-summary[data-vector-matches]")) {
        summary.textContent = t("vector.summary", {
          count: Number(summary.dataset.vectorMatches),
          collection: summary.dataset.vectorCollection,
          phase: t(summary.dataset.vectorInitial === "true" ? "vector.initial" : "vector.next")
        });
      }
      for (const button of group.querySelectorAll(".artifact-download[data-download-filename]")) {
        button.textContent = t("download.button", {filename: button.dataset.downloadFilename});
      }
    }
    for (const button of document.querySelectorAll("button[data-runtime-toggle]")) {
      button.textContent = t(button.dataset.toggleEnabled === "true" ? "toggle.disable" : "toggle.enable");
      if (button.dataset.permanentlyDisabled === "true") button.title = t("toggle.mcpDisabled");
    }
    if (currentContextPayload) {
      processServerMessage({data: JSON.stringify({type: "working_context", ...currentContextPayload})});
    }
    if (sessionsDialog.open) void refreshSessions().catch(showApiError);
  });

  setBusy(true);
  void bootstrap();

  newSessionButton.addEventListener("click", () => { void createNewTab(); });
  listSessionsButton.addEventListener("click", () => {
    sessionsDialog.showModal();
    void refreshSessions().catch(showApiError);
  });
  closeSessionsButton.addEventListener("click", () => sessionsDialog.close());
  refreshSessionsButton.addEventListener("click", () => {
    void refreshSessions().catch(showApiError);
  });

  showWorkingContext.addEventListener("click", () => {
    workingMessagesJson.textContent = t("loading");
    workingToolsList.textContent = t("loading");
    workingContextsList.textContent = t("loading");
    okfState.replaceChildren();
    setContextTab("messages");
    if (!workingContextDialog.open) {
      workingContextDialog.showModal();
    }
    requestWorkingContext();
  });

  refreshWorkingContext.addEventListener("click", () => {
    workingMessagesJson.textContent = t("loading");
    workingToolsList.textContent = t("loading");
    workingContextsList.textContent = t("loading");
    okfState.replaceChildren();
    requestWorkingContext();
  });

  closeWorkingContext.addEventListener("click", () => {
    workingContextDialog.close();
  });

  contextTabMessages.addEventListener("click", () => setContextTab("messages"));
  contextTabTools.addEventListener("click", () => setContextTab("tools"));
  contextTabContexts.addEventListener("click", () => setContextTab("contexts"));
  contextTabEvidences?.addEventListener("click", () => setContextTab("evidences"));

  // Evidence reads are independent from the historical LLM Context payload.
  // Only the selected run is queried, and source bodies are fetched on demand.
  function initializeEvidenceDialog() {
    const panel = contextPanelEvidences;
    if (!panel || !contextTabEvidences) return;
    const element = id => panel.querySelector("#" + id);
    const list = element("evidence-list");
    const status = element("evidence-status");
    const error = element("evidence-error");
    const add = element("evidence-add");
    const editor = element("evidence-editor");
    const id = element("evidence-id");
    const type = element("evidence-type");
    const statement = element("evidence-statement");
    const refs = element("evidence-refs");
    const sourceList = element("evidence-source-list");
    const save = element("evidence-save");
    const cancel = element("evidence-cancel");
    const detail = element("evidence-source-detail");
    const sourceTitle = element("evidence-source-title");
    const sourceStatus = element("evidence-source-status");
    const sourceContent = element("evidence-source-content");
    const sourceClose = element("evidence-source-close");
    const sourcePrev = element("evidence-source-prev");
    const sourceNext = element("evidence-source-next");
    if ([list, status, error, add, editor, id, type, statement, refs, sourceList, save,
         cancel, detail, sourceTitle, sourceStatus, sourceContent, sourceClose, sourcePrev, sourceNext].some(item => !item)) return;
    let snapshot = null;
    let selectedRun = null;
    let selectedSession = null;
    let selectionVersion = 0;
    let pending = false;
    let editingId = null;
    let timer = null;
    let readError = false;
    let sourceVersion = 0;
    let sourcePage = null;
    let lastRunCatalog = null;
    const visible = () => workingContextDialog.open && !panel.classList.contains("hidden") && !contextTabEvidences.hidden;
    const eligible = run => run === "main" || String(run).startsWith("sub-");
    const writable = () => Boolean(selectedRun === "main" && snapshot?.editable && sessionId &&
      (!busy || Boolean(pausedInterruptId)) && !pending);
    const endpoint = () => "/ui/sessions/" + encodeURIComponent(sessionId) + "/evidences";
    const sourceLabel = source => [source.ref, source.type, source.label].filter(Boolean).join(" · ");

    function controls() {
      const editable = writable();
      add.disabled = !editable || !editor.hidden;
      add.hidden = selectedRun !== "main";
      save.disabled = !editable;
      id.disabled = !editable || editingId !== null;
      type.disabled = statement.disabled = refs.disabled = !editable;
      for (const button of list.querySelectorAll("button[data-evidence-mutation]")) button.disabled = !editable || !editor.hidden;
      status.textContent = t(!eligible(selectedRun) ? "evidence.noRunState" : !snapshot ? "loading" :
        !snapshot.enabled ? "evidence.disabled" : selectedRun !== "main" ? "evidence.subRunReadOnly" :
        snapshot.editable && (!busy || Boolean(pausedInterruptId)) ? "evidence.editable" : "evidence.readOnly");
    }

    function closeSource() {
      sourceVersion++;
      sourcePage = null;
      detail.hidden = true;
      sourceContent.textContent = "";
      sourceContent.hidden = true;
    }

    function renderSourcePage() {
      if (!sourcePage) return;
      const page = sourcePage;
      sourceTitle.textContent = sourceLabel(page);
      sourceContent.hidden = !page.available;
      sourceContent.textContent = page.content ?? "";
      sourceStatus.textContent = t(page.available ? "evidence.sourceRange" : "evidence.sourceUnavailable", {
        start: page.total_chars ? page.offset + 1 : 0,
        end: page.offset + (page.content ? Array.from(page.content).length : 0), total: page.total_chars
      });
      sourcePrev.hidden = !page.available || page.previous_offset === null;
      sourceNext.hidden = !page.available || page.next_offset === null;
    }

    async function openSource(ref, offset = 0) {
      if (!visible() || !sessionId || !eligible(selectedRun)) return;
      const version = ++sourceVersion;
      const sid = sessionId, run = selectedRun;
      detail.hidden = false;
      detail.scrollIntoView({block: "nearest"});
      sourcePage = null;
      sourceTitle.textContent = ref;
      sourceStatus.textContent = t("loading");
      sourceContent.textContent = "";
      sourceContent.hidden = sourcePrev.hidden = sourceNext.hidden = true;
      try {
        const query = "?run_id=" + encodeURIComponent(run) + "&source_ref=" + encodeURIComponent(ref) + "&offset=" + offset;
        const page = await (await api(endpoint() + query)).json();
        if (version !== sourceVersion || sid !== sessionId || run !== selectedRun || !visible()) return;
        sourcePage = page;
        renderSourcePage();
      } catch (failure) {
        if (version !== sourceVersion || sid !== sessionId || run !== selectedRun || !visible()) return;
        sourceStatus.textContent = failure.status === 404 ? t("evidence.sourceUnavailable") : String(failure?.message || failure);
      }
    }

    function sourceButton(source) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "secondary evidence-source-link";
      button.textContent = sourceLabel(source);
      button.addEventListener("click", () => void openSource(source.ref));
      return button;
    }

    function startEditor(record = null) {
      if (!writable()) return;
      editingId = record ? record.id : null;
      id.value = record?.id || "";
      type.value = record?.type || "observation";
      statement.value = record?.statement || "";
      refs.value = (record?.sources || []).filter(source =>
        !(source.type === "user_evidence" && source.label === record.id))
        .map(source => source.ref).filter(Boolean).join(", ");
      editor.hidden = false;
      controls();
      (record ? statement : id).focus();
    }

    function render() {
      list.replaceChildren();
      sourceList.replaceChildren();
      if (snapshot) {
        for (const source of snapshot.sources) {
          const item = document.createElement("li");
          item.append(sourceButton(source));
          sourceList.append(item);
        }
        if (!snapshot.evidences.length) list.textContent = t("evidence.empty");
        for (const record of snapshot.evidences) {
          const item = document.createElement("article");
          item.className = "evidence-item";
          const heading = document.createElement("strong");
          heading.textContent = record.id;
          const meta = document.createElement("div");
          meta.className = "meta";
          meta.textContent = t("evidence." + record.type) + " · " + t("evidence." + record.validation_status);
          const content = document.createElement("p");
          content.textContent = record.statement;
          const sources = document.createElement("div");
          sources.className = "state-source";
          for (const source of record.sources) sources.append(sourceButton(source));
          item.append(heading, meta, content, sources);
          if (selectedRun === "main") {
            const actions = document.createElement("div");
            actions.className = "dialog-actions";
            const edit = document.createElement("button");
            const remove = document.createElement("button");
            for (const button of [edit, remove]) {
              button.type = "button";
              button.className = "secondary";
              button.dataset.evidenceMutation = "true";
            }
            edit.textContent = t("evidence.edit");
            remove.textContent = t("evidence.delete");
            edit.addEventListener("click", () => startEditor(record));
            remove.addEventListener("click", () => {
              if (writable() && window.confirm(t("evidence.confirmDelete", {id: record.id}))) {
                void request("DELETE", {evidence_ids: [record.id]});
              }
            });
            actions.append(edit, remove);
            item.append(actions);
          }
          list.append(item);
        }
      }
      controls();
    }

    async function request(method = "GET", body = undefined) {
      if (!visible() || pending || !eligible(selectedRun) || (method !== "GET" && !writable()) || !sessionId) return;
      const sid = sessionId, run = selectedRun, version = selectionVersion;
      pending = true;
      controls();
      try {
        const url = endpoint() + (method === "GET" ? "?run_id=" + encodeURIComponent(run) : "");
        const next = await (await api(url, method, body)).json();
        if (version !== selectionVersion || sid !== sessionId || run !== selectedRun || !visible()) return;
        const changed = JSON.stringify(snapshot) !== JSON.stringify(next);
        snapshot = next;
        // Refresh the shared run selector only when the lightweight catalog
        // changes, not on every Evidence poll (the context payload may be large).
        if (Array.isArray(next.sub_runs)) {
          const catalog = JSON.stringify(next.sub_runs);
          const shown = JSON.stringify([...contextRunSelect.options].map(option => option.value).filter(value => value.startsWith("sub-")));
          if (catalog !== lastRunCatalog && catalog !== shown) requestWorkingContext();
          lastRunCatalog = catalog;
        }
        if (method !== "GET") {
          editor.hidden = true;
          editingId = null;
          closeSource();
        }
        if (changed || method !== "GET") render();
        if (method !== "GET" || readError) error.hidden = true;
        readError = false;
      } catch (failure) {
        if (version !== selectionVersion || sid !== sessionId || run !== selectedRun || !visible()) return;
        error.textContent = String(failure?.message || failure);
        error.hidden = false;
        readError = method === "GET";
        if (readError || failure.status === 409 || failure.status === 403) {
          snapshot = null;
          closeSource();
          render();
          if (failure.status === 404 && run !== "main") requestWorkingContext();
        }
      } finally {
        pending = false;
        controls();
        if (visible() && (version !== selectionVersion || sid !== selectedSession || run !== selectedRun)) void request();
      }
    }

    function resetSelection() {
      selectionVersion++;
      snapshot = null;
      editingId = null;
      editor.hidden = true;
      error.hidden = true;
      readError = false;
      closeSource();
    }

    refreshEvidencePanel = () => {
      if (!visible()) {
        if (timer !== null) window.clearInterval(timer);
        timer = null;
        // Switching to Messages/Tools within the same dialog should not
        // discard an in-progress edit. Changing run/session or closing it does.
        if (workingContextDialog.open && selectedRun === contextRunSelect.value && selectedSession === sessionId) {
          closeSource();
          return;
        }
        selectedRun = selectedSession = null;
        lastRunCatalog = null;
        resetSelection();
        return;
      }
      if (selectedRun !== contextRunSelect.value || selectedSession !== sessionId) {
        selectedRun = contextRunSelect.value;
        selectedSession = sessionId;
        resetSelection();
        render();
      }
      if (editor.hidden) void request();
      if (timer === null) timer = window.setInterval(() => { if (editor.hidden) void request(); }, 2000);
    };
    workingContextDialog.addEventListener("close", refreshEvidencePanel);
    add.addEventListener("click", () => startEditor());
    cancel.addEventListener("click", () => {
      editor.hidden = true;
      editingId = null;
      controls();
    });
    sourceClose.addEventListener("click", closeSource);
    sourcePrev.addEventListener("click", () => { if (sourcePage?.previous_offset != null) void openSource(sourcePage.ref, sourcePage.previous_offset); });
    sourceNext.addEventListener("click", () => { if (sourcePage?.next_offset != null) void openSource(sourcePage.ref, sourcePage.next_offset); });
    editor.addEventListener("submit", event => {
      event.preventDefault();
      if (!writable()) return;
      void request(editingId === null ? "POST" : "PATCH", {
        id: id.value, type: type.value, statement: statement.value,
        source_refs: refs.value.split(",").map(value => value.trim()).filter(Boolean)
      });
    });
    window.addEventListener("cli-agent-language-change", () => { render(); renderSourcePage(); });
  }
  initializeEvidenceDialog();

  if (editSystemPrompt && systemPromptDialog) {
    const field = systemPromptDialog.querySelector("#system-prompt-value");
    const status = systemPromptDialog.querySelector("#system-prompt-status");
    const error = systemPromptDialog.querySelector("#system-prompt-error");
    const apply = systemPromptDialog.querySelector("#system-prompt-apply");
    const reset = systemPromptDialog.querySelector("#system-prompt-reset");
    const close = systemPromptDialog.querySelector("#system-prompt-close");
    if (field && status && error && apply && reset && close) {
      let pending = false;
      let loaded = false;
      let overridden = false;
      let current = "";
      function renderStatus() {
        status.textContent = t(overridden ? "systemPrompt.overridden" : "systemPrompt.default");
      }
      function controls() {
        field.disabled = pending || !loaded;
        apply.disabled = pending || !loaded || !field.value.trim() || field.value === current;
        reset.disabled = pending || !loaded || !overridden;
      }
      function load(payload) {
        current = payload.prompt;
        overridden = payload.overridden === true;
        field.value = current;
        loaded = true;
        renderStatus();
      }
      function showError(exc) {
        error.textContent = String(exc?.message || exc);
        error.hidden = false;
      }
      function endpoint() {
        return "/ui/sessions/" + encodeURIComponent(sessionId) + "/system-prompt";
      }
      async function change(value) {
        if (pending || busy || !sessionId || !loaded) return;
        pending = true;
        error.hidden = true;
        controls();
        try {
          load(await (await api(endpoint(), "PATCH", {prompt: value})).json());
        } catch (exc) {
          showError(exc);
        } finally {
          pending = false;
          controls();
        }
      }
      editSystemPrompt.addEventListener("click", async () => {
        if (pending || busy || !sessionId) return;
        pending = true;
        loaded = false;
        field.value = "";
        status.textContent = "";
        error.hidden = true;
        controls();
        systemPromptDialog.showModal();
        try {
          load(await (await api(endpoint())).json());
        } catch (exc) {
          showError(exc);
        } finally {
          pending = false;
          controls();
        }
      });
      field.addEventListener("input", controls);
      apply.addEventListener("click", () => { void change(field.value); });
      reset.addEventListener("click", () => { void change(null); });
      close.addEventListener("click", () => systemPromptDialog.close());
      window.addEventListener("cli-agent-language-change", () => {
        if (loaded) renderStatus();
      });
    } else {
      editSystemPrompt.hidden = true;
    }
  }

  resetHistory.addEventListener("click", () => {
    if (busy || !sessionId) {
      return;
    }
    if (!window.confirm(t("history.confirmReset"))) {
      return;
    }
    socket.send(JSON.stringify({ type: "reset_history" }));
  });

  form.addEventListener("submit", (event) => {
    event.preventDefault();
    if (busy || !sessionId) {
      return;
    }
    const content = prompt.value.trim();
    if (readingImages || (!content && !selectedImages.length)) {
      return;
    }
    // A rejected session-exit confirmation is not a run. Do not mark the
    // composer busy or append a fake conversation turn before confirmation.
    if (!pendingCommand && !selectedImages.length && ["exit", "quit"].includes(content.toLowerCase())) {
      void deleteUnusedSession(sessionId).catch(showApiError);
      return;
    }
    // Group subsequent tool events with this user turn, across approvals.
    activeToolGroup = null;
    const images = pendingCommand ? [] : selectedImages.map(({mime_type, data}) => ({mime_type, data}));
    addMessage("user", content, null, images);
    prompt.value = "";
    clearImages();
    if (pendingCommand) {
      const command = pendingCommand;
      resetPendingCommand();
      sendCommand(command, content);
      return;
    }
    socket.send(JSON.stringify({ type: "message", content, ...(images.length ? {images} : {}) }));
    setBusy(true);
  });

  prompt.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      form.requestSubmit();
    }
  });

  for (const button of commandButtons) {
    button.addEventListener("click", () => {
      beginCommand(button.dataset.command);
    });
  }

  stopRun.addEventListener("click", () => {
    void dispatchAction({type: "pause_run"}).catch(showApiError);
  });

  resumeRun.addEventListener("click", () => {
    void dispatchAction({type: "pause_response", resume: true}).catch(showApiError);
  });
  endRun.addEventListener("click", () => {
    void dispatchAction({type: "pause_response", resume: false}).catch(showApiError);
  });

  cancelCommand.addEventListener("click", () => {
    if (pendingCommand) {
      addMessage("system", t("commands.cancelled"));
    }
    resetPendingCommand();
    prompt.focus();
  });

  approval.addEventListener("click", (event) => {
    const button = event.target.closest("button[data-decision]");
    if (!button || !pendingApprovalId || !sessionId || approvalSubmitting) {
      return;
    }
    socket.send(JSON.stringify({
      type: "approval_response",
      id: pendingApprovalId,
      decision: button.dataset.decision
    }));
  });

  approval.addEventListener("cancel", (event) => {
    event.preventDefault();
    if (pendingApprovalId && sessionId && !approvalSubmitting) {
      socket.send(JSON.stringify({
        type: "approval_response",
        id: pendingApprovalId,
        decision: "no"
      }));
    }
  });

  quit.addEventListener("click", () => {
    if (sessionId && !busy) {
      void deleteUnusedSession(sessionId).catch(showApiError);
    }
  });
  });
})();
