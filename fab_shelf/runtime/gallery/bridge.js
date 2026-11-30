"use strict";

let localSource = "all";
let bridgeState = null;
let renderedBridgeRevision = null;
let bridgeTimer = 0;
let bridgeTicket = 0;
let bridgeActionPending = false;
let bridgeStartedHere = false;
let bridgeCancelling = false;

function bridgeScanning(state) {
  return state === "discovering" || state === "scanning";
}

function bridgeAffectsView() {
  return scope === "favorites" || (scope === "local" && ["all", "bridge"].includes(localSource));
}

function selectLocalSource(source) {
  resetFilters();
  localSource = source;
  batchAssets.clear();
  selecting = false;
  for (const key of visibleBranches.keys()) {
    if (["local", "favorites"].includes(JSON.parse(key)[0])) visibleBranches.delete(key);
  }
  return load();
}

function renderBridgeBanner(inLocal) {
  const banner = $("#bridgeBanner");
  if (!banner) return;
  const dismissed = localStorage.getItem("fab-bridge-banner-dismissed") === "1";
  const show = Boolean(inLocal && bridgeState && !bridgeState.path && !bridgeScanning(bridgeState.state) && !dismissed);
  banner.hidden = !show;
}

function bridgeToolbar(inLocal) {
  $("#localSources").hidden = !inLocal;
  $("#bridgeImport").hidden = !inLocal;
  for (const entry of $("#localSources").querySelectorAll("button")) {
    entry.setAttribute("aria-pressed", String(entry.dataset.source === localSource));
  }
  const state = bridgeState?.state;
  const label = bridgeScanning(state) ? "正在扫描 Bridge 素材库" :
    bridgeState?.path ? "管理 Bridge 素材库" : "导入 Bridge 资产";
  $("#bridgeImport").textContent = tr(label);
  renderBridgeBanner(inLocal);
}

function renderBridgeLibrary() {
  const result = bridgeState || {};
  const { state, path, connected, assets, total, done, found, recognized, missing, unsupported, invalid } = result;
  const scanning = bridgeScanning(state);
  bridgeToolbar(scope === "local");
  $("#bridgeHeading").textContent = tr(path ? "管理 Bridge 素材库" : "导入 Bridge 资产");
  $("#bridgeGuide").hidden = Boolean(path) || scanning;
  const directory = scanning ? result.target || path : path;
  $("#bridgePath").hidden = !directory;
  $("#bridgePath").textContent = directory || "";
  for (const [selector, show] of [
    ["#bridgeChoose", !path && !scanning],
    ["#bridgeRescan", path && connected && !scanning],
    ["#bridgeRelocate", path && !scanning],
    ["#bridgeRemove", path && !scanning],
    ["#bridgeCancel", scanning],
    ["#bridgeView", assets && !scanning && connected],
  ]) {
    const control = $(selector);
    control.hidden = !show;
    control.disabled = bridgeActionPending || (selector === "#bridgeCancel" && bridgeCancelling);
  }
  const progress = $("#bridgeProgress");
  progress.hidden = !scanning && state !== "complete";
  if (state === "discovering") {
    progress.removeAttribute("value");
  } else {
    progress.value = state === "complete" ? 100 : total ? Math.min(99, Math.floor(done * 100 / total)) : 0;
  }

  let summary = "";
  if (bridgeCancelling && scanning) summary = tr("正在取消扫描…");
  else if (state === "discovering") summary = tr("正在查找 Bridge 素材…") + " " + found;
  else if (state === "scanning") {
    summary = tr("已检查") + " " + done + " / " + total + " · " + tr("已识别") + " " + recognized;
  } else if (state === "failed") summary = tr(result.message);
  else if (state === "cancelled") summary = tr("已取消扫描，保留上次登记");
  else if (path && !connected) summary = tr("Bridge 素材库未连接");
  else if (path) summary = tr("已登记 Bridge 资产") + " " + assets;

  const skipped = [
    [missing, "缺少文件"],
    [unsupported, "格式暂不支持"],
    [invalid, "无法读取"],
  ].filter(([count]) => count).map(([count, label]) => tr(label) + " " + count);
  $("#bridgeScan").hidden = !summary;
  if ($("#bridgeSummary").textContent !== summary) $("#bridgeSummary").textContent = summary;
  $("#bridgeSkipped").hidden = !skipped.length;
  $("#bridgeSkipped").textContent = skipped.join(" · ");
  const skippedItems = Array.isArray(result.skippedItems) ? result.skippedItems : [];
  const skippedDetails = $("#bridgeSkippedDetails");
  const skippedList = $("#bridgeSkippedList");
  const skippedSummary = $("#bridgeSkippedSummary");
  if (skippedDetails && skippedList && skippedSummary) {
    const reasonLabels = {
      unsupported: "格式暂不支持（如 UE UAsset）",
      missing: "缺少可用模型或贴图",
      invalid: "无法读取",
    };
    skippedDetails.hidden = !skippedItems.length || scanning;
    if (skippedItems.length) {
      const totalSkipped = (missing || 0) + (unsupported || 0) + (invalid || 0);
      skippedSummary.textContent = tr("查看跳过明细") + " (" + (totalSkipped > skippedItems.length ? skippedItems.length + "/" + totalSkipped : skippedItems.length) + ")";
      skippedList.replaceChildren(...skippedItems.map(entry => {
        const li = el("li");
        li.append(el("span", "name", entry.name || ""), document.createTextNode(" — " + tr(reasonLabels[entry.reason] || entry.reason || "无法读取")));
        return li;
      }));
    } else {
      skippedDetails.open = false;
      skippedList.replaceChildren();
    }
  }
}

function acceptBridgeState(result) {
  const previous = bridgeState;
  bridgeState = result;
  if (!bridgeScanning(result.state)) bridgeCancelling = false;
  renderBridgeLibrary();
  if (bridgeScanning(result.state)) return;
  const startedHere = bridgeStartedHere;
  bridgeStartedHere = false;
  const completedHere = startedHere && result.state === "complete";
  if (completedHere && scope === "local" && localSource !== "bridge") selectLocalSource("bridge");
  else if (bridgeAffectsView() && renderedBridgeRevision !== null &&
           (renderedBridgeRevision !== result.revision || previous?.connected !== result.connected)) load();
  if (completedHere && !$("#bridgeLibrary").open) toast(tr("已登记 Bridge 资产") + " " + result.assets);
}

async function pollBridgeLibrary() {
  clearTimeout(bridgeTimer);
  const ticket = ++bridgeTicket;
  try {
    const result = await rpc("bridgeStatus");
    if (ticket !== bridgeTicket) return;
    acceptBridgeState(result);
  } catch (error) {
    if (ticket === bridgeTicket) toast(error.message);
  } finally {
    if (ticket === bridgeTicket && bridgeScanning(bridgeState?.state)) {
      bridgeTimer = setTimeout(pollBridgeLibrary, 350);
    }
  }
}

async function bridgeLibraryAction(op, settings = {}) {
  if (bridgeActionPending) return;
  bridgeActionPending = true;
  ++bridgeTicket;
  clearTimeout(bridgeTimer);
  renderBridgeLibrary();
  try {
    const result = await rpc(op, settings);
    if (op === "bridgeScan" && result) {
      bridgeStartedHere = true;
      acceptBridgeState({ ...bridgeState, ...result });
    } else if (op === "bridgeRemove") {
      acceptBridgeState(result);
      if (scope === "local") selectLocalSource("bridge");
    } else if (op === "bridgeCancel") {
      acceptBridgeState(result);
    }
  } catch (error) {
    toast(error.message);
  } finally {
    bridgeActionPending = false;
    renderBridgeLibrary();
    pollBridgeLibrary();
  }
}

function openBridgeLibrary() {
  $("#bridgeRemoveConfirm").hidden = true;
  renderBridgeLibrary();
  $("#bridgeLibrary").showModal();
  layoutFab();
  if (!bridgeActionPending) pollBridgeLibrary();
}

function initBridgeLibrary() {
  setInterval(() => {
    if (bridgeAffectsView() && bridgeState?.path && !document.hidden &&
        !bridgeActionPending && !bridgeScanning(bridgeState.state)) pollBridgeLibrary();
  }, 6000);
  for (const entry of $("#localSources").querySelectorAll("button")) {
    entry.onclick = () => selectLocalSource(entry.dataset.source);
  }
  const choose = relocate => bridgeLibraryAction("bridgeScan", {
    choose: true,
    relocate,
    directory: bridgeState?.path,
    caption: tr("请选择 Bridge 素材库文件夹"),
  });
  $("#bridgeImport").onclick = openBridgeLibrary;
  if ($("#bridgeBannerAction")) $("#bridgeBannerAction").onclick = openBridgeLibrary;
  if ($("#bridgeBannerDismiss")) {
    $("#bridgeBannerDismiss").onclick = () => {
      localStorage.setItem("fab-bridge-banner-dismissed", "1");
      renderBridgeBanner(scope === "local");
    };
  }
  $("#bridgeClose").onclick = () => $("#bridgeLibrary").close();
  $("#bridgeChoose").onclick = () => choose(false);
  $("#bridgeRescan").onclick = () => bridgeLibraryAction("bridgeScan");
  $("#bridgeRelocate").onclick = () => choose(true);
  $("#bridgeRemove").onclick = () => {
    $("#bridgeRemoveConfirm").hidden = false;
    $("#bridgeKeep").focus();
  };
  $("#bridgeKeep").onclick = () => {
    $("#bridgeRemoveConfirm").hidden = true;
    $("#bridgeRemove").focus();
  };
  $("#bridgeForget").onclick = () => {
    $("#bridgeRemoveConfirm").hidden = true;
    bridgeLibraryAction("bridgeRemove");
  };
  $("#bridgeCancel").onclick = () => {
    bridgeCancelling = true;
    bridgeLibraryAction("bridgeCancel");
  };
  $("#bridgeView").onclick = () => {
    $("#bridgeLibrary").close();
    if (scope !== "local" || localSource !== "bridge") {
      scope = "local";
      selectLocalSource("bridge");
    } else load();
  };
}

function bridgeSizeLabel(pixels) {
  if (!pixels) return tr("贴图尺寸待确认");
  const [width, height] = pixels;
  const label = width === height && width % 1024 === 0 ? width / 1024 + "K · " : "";
  return label + width + "×" + height;
}

function bridgeChoice(asset, models) {
  const saved = choices.get(asset.uid);
  const preferred = selection(asset);
  const model = models.find(m => m.id === saved?.bridgeModel) ||
    models.find(m => m.modelTiers?.includes(preferred.modelTier)) ||
    models.find(m => m.sizes.some(s => s.pixels && Math.max(...s.pixels) === preferred.k * 1024)) ||
    models[0];
  const size = model.sizes.find(s => s.id === saved?.bridgeSize) ||
    model.sizes.filter(s => s.pixels).sort((a,b) =>
      Math.abs(Math.max(...a.pixels) - preferred.k*1024) - Math.abs(Math.max(...b.pixels) - preferred.k*1024))[0] ||
    model.sizes[0];
  return {model, size};
}

function rememberBridgeChoice(asset, model, size) {
  const previous = selection(asset);
  choices.set(asset.uid, {bridgeModel:model.id, bridgeSize:size.id,
    k:size.pixels ? Math.max(...size.pixels) / 1024 : previous.k,
    modelTier:model.modelTiers?.includes(previous.modelTier) ? previous.modelTier : model.modelTier});
}

function bridgePicker(label, entries, active, onPick) {
  if (entries.length === 1) {
    const info = el("span", "bridge-value", entries[0].label);
    info.title = entries[0].title || info.textContent;
    return info;
  }
  const picker = el("select", "bridge-choice");
  picker.ariaLabel = picker.title = tr(label);
  const labels = entries.map(item => item.label);
  entries.forEach((item, index) => {
    const duplicate = labels.indexOf(item.label) !== labels.lastIndexOf(item.label);
    const option = el("option", null, duplicate ? item.label + " · " + item.title : item.label);
    option.value = index;
    if (item.title) option.title = item.title;
    picker.append(option);
  });
  picker.selectedIndex = active;
  picker.onchange = () => onPick(entries[picker.selectedIndex]);
  return picker;
}

function bridgeSizeItem(model, size) {
  const [w,h] = size.pixels || [];
  const label = w && w === h && w % 1024 === 0 ? (w / 1024) + "K" : bridgeSizeLabel(size.pixels);
  return {model,size,label,title:[model.name, bridgeSizeLabel(size.pixels), size.label].filter(Boolean).join(" · ")};
}

function bridgeCard(node, photo, body, asset) {
  const models = asset.bridgeModels || [];
  const levels = el("div", "levels bridge-levels");
  const info = el("small", "texture-info bridge-size");
  const actions = el("div", "actions");
  const primary = button(asset.connected ? "导入" : "重新定位", async () => {
    if (!asset.connected) return openBridgeLibrary();
    const {model,size} = bridgeChoice(asset, models);
    primary.disabled = true;
    try {
      const recipe = baseRecipe(asset, model.modelTiers.includes(selection(asset).modelTier) ?
        selection(asset).modelTier : model.modelTier);
      toast(await rpc("bridgeImport", {uid:asset.uid,model:model.id,size:size.id,recipe}));
    } catch (error) {
      toast(error.message);
      pollBridgeLibrary();
    } finally { primary.disabled = false; }
  }, "primary");
  actions.append(primary);
  photo.append(levels);
  body.append(actions, info);
  const isModel = asset.kind === "3d-model";
  const pick = item => {
    rememberBridgeChoice(asset, item.model, item.size);
    node.refreshActions();
  };
  const addSizes = (target, entries, selected) => {
    target.append(bridgePicker("贴图分辨率", entries,
      entries.findIndex(item => item.model === selected.model && item.size === selected.size), pick));
  };
  node.refreshActions = () => {
    levels.replaceChildren(); info.replaceChildren();
    if (!asset.connected || !models.length) {
      levels.hidden = true;
      primary.disabled = asset.connected;
      info.textContent = tr(asset.connected ? "所选规格没有可用的已启用贴图通道" : "Bridge 素材库未连接");
      return;
    }
    const selected = bridgeChoice(asset, models);
    if (isModel) {
      const geometry = models.map(model => ({model, label:model.lod != null ? "LOD " + model.lod :
        tr(meshTiers[model.modelTier] || "原始文件"), title:model.name}));
      levels.append(bridgePicker("模型格式与 LOD", geometry, models.indexOf(selected.model), item =>
        pick(bridgeChoice(asset, [item.model]))));
      const entries = selected.model.sizes.map(size => bridgeSizeItem(selected.model,size));
      info.append(document.createTextNode(tr("贴图分辨率") + " · "));
      addSizes(info, entries, selected);
    } else {
      addSizes(levels, models.flatMap(model => model.sizes.map(size => bridgeSizeItem(model,size))), selected);
      info.textContent = tr("Bridge 资产");
    }
  };
  node.refreshActions();
}

async function bridgeAssetDetails(asset, target) {
  const details = el("div", "bridge-specs");
  const feedback = el("p", "asset-feedback", "正在读取…");
  feedback.role = "status";
  details.append(feedback);
  target.append(details);
  try {
    const result = await rpc("bridgeDetails", { uid: asset.uid });
    if (!details.isConnected) return;
    if (!result.connected || !result.models.length) {
      feedback.textContent = tr(result.connected ? "此 Bridge 规格已变化，请重新打开详情" : "Bridge 素材库未连接");
      details.append(button("管理 Bridge 素材库", () => {
        $("#inspect").close();
        openBridgeLibrary();
      }));
      return;
    }

    const modelLabel = el("label", "field", asset.kind === "3d-model" ? "模型格式与 LOD" : "本地文件");
    const model = el("select");
    const preferred = bridgeChoice(asset, result.models);
    for (const choice of result.models) {
      const label = [tr(choice.fmt), choice.lod == null ? "" : "LOD " + choice.lod, choice.name].filter(Boolean);
      const option = el("option", "name", label.join(" · "));
      option.value = choice.id;
      model.append(option);
    }
    model.value=preferred.model.id;
    modelLabel.append(model);
    modelLabel.hidden = asset.kind !== "3d-model" && result.models.length === 1;
    const resolutionLabel = el("label", "field", "贴图分辨率");
    const resolution = el("select");
    const override = optionalRecipe(asset);
    resolutionLabel.append(resolution);
    model.onchange = () => {
      const previous = resolution.value;
      const sizes = result.models[model.selectedIndex].sizes;
      resolution.replaceChildren(...sizes.map(({ id, pixels, label }) => {
        const option = el("option", "name", [bridgeSizeLabel(pixels), label].filter(Boolean).join(" · "));
        option.value = id;
        return option;
      }));
      if (sizes.some(size => size.id === previous)) resolution.value = previous;
      else {
        resolution.value=bridgeChoice(asset, [result.models[model.selectedIndex]]).size.id;
      }
    };
    model.onchange();

    const controls = el("div", "controls");
    const submit = async op => {
      model.disabled = resolution.disabled = true;
      for (const control of controls.children) control.disabled = true;
      feedback.textContent = tr(op === "bridgePublish" ? "正在生成 Blender 资产…" : "正在准备 Bridge 文件…");
      try {
        const selectedModel = result.models[model.selectedIndex];
        rememberBridgeChoice(asset, selectedModel, selectedModel.sizes[resolution.selectedIndex]);
        tiles.get(asset.uid)?.refreshActions?.();
        const response = await rpc(op, { uid: asset.uid, model: model.value, size: resolution.value,recipe:override.read() });
        if (op === "bridgePublish") {
          const state = response.created ? "已加入 Blender 资产库" :
            response.located ? "已在 Blender 中定位" : "已在 Blender 资产库";
          feedback.textContent = tr(state) + " · " + response.library + " · " + response.title;
        } else {
          feedback.textContent = tr(response);
        }
      } catch (error) {
        feedback.textContent = tr(error.message);
      } finally {
        model.disabled = resolution.disabled = false;
        for (const control of controls.children) control.disabled = false;
      }
    };
    controls.append(button("导入 Blender", () => submit("bridgeImport"), "primary"));
    if (asset.kind !== "decal") controls.append(button("加入 Blender 资产库", () => submit("bridgePublish")));
    feedback.textContent = "";
    details.prepend(modelLabel, resolutionLabel, override.node, controls);
  } catch (error) {
    feedback.textContent = tr(error.message);
  }
}
