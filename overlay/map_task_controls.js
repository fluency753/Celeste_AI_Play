"use strict";

// Shared by the console and the controller-owned HUD. Each page supplies its own transport.
function mapTaskOptions(maps) {
  return maps.map((row, index) => new Option(
    [row.lobby_name || row.level_set, row.name_zh || row.name || row.sid, row.side_label || row.side,
     row.lobby_role === "heart_side" ? "Heart Side" : "", row.sid].filter(Boolean).join(" · "), index));
}

function mapTaskGoal(row, kind, room) {
  const goal = { kind, map: { sid: row.sid, mode: row.mode } };
  if (kind === "room") {
    goal.room = room.trim();
    if (!goal.room) throw new Error("请填写实际房间名");
  }
  return goal;
}

function describeMapGoal(goal, name, side) {
  const kind = {clear: "通关", enter: "入场", room: "到达房间", lobby: "完成大厅"}[goal.kind];
  const label = side && side !== "A" && side !== "A面" ? side : goal.map.mode ? `mode ${goal.map.mode}` : "";
  return [name || goal.map.sid, label, goal.room ? `${kind} ${goal.room}` : kind].filter(Boolean).join(" · ");
}

function createMapTaskControls({readCatalog, submit, changed, report}) {
  const $ = id => document.getElementById(id);
  const box = $("mapTaskBox");
  box.innerHTML = `
    <summary>运行时地图任务</summary>
    <p class="hint" id="mapTaskProgress"></p>
    <p class="hint" id="mapTaskRemaining" hidden></p>
    <div id="mapTaskRequests"></div>
    <p id="mapActionStatus" role="status"></p>
    <div id="liveMapTaskEditor" hidden>
      <div class="controls control-buttons">
        <button class="btn small" type="button" id="loadLiveMapCatalog">读取本次地图目录</button>
      </div>
      <div class="row map-controls-row" style="margin-top:8px">
        <label class="field">地图<select id="liveMapTaskMap"></select></label>
        <label class="field">条件<select id="liveMapTaskKind">
          <option value="clear">通关地图</option><option value="enter">进入地图</option>
          <option value="room">到达房间</option><option value="lobby">完成 lobby</option>
        </select></label>
        <label class="field" id="liveMapTaskRoomField" hidden>房间名<input id="liveMapTaskRoom" type="text"></label>
        <label class="field" id="liveMapTaskProofField" hidden>完成依据<select id="liveMapTaskProof"></select></label>
      </div>
      <div class="controls control-buttons" style="margin:8px 0">
        <button class="btn small primary" type="button" id="appendLiveMapGoal">追加到目标末尾</button>
        <span class="note" id="liveMapTaskNote" role="status"></span>
      </div>
    </div>`;
  const select = $("liveMapTaskMap"), status = $("mapActionStatus");
  const outstanding = new Map();
  let run, control, writable, maps = [], pending = null, loading = false, retryId = null;

  function update(directory, snapshot, canWrite) {
    if (directory !== run) {
      run = directory;
      maps = [];
      pending = outstanding.get(run) || null;
      retryId = null;
      loading = false;
      select.replaceChildren();
      $("liveMapTaskRoom").value = "";
      $("liveMapTaskProof").replaceChildren();
      status.textContent = pending ? "等待主控确认…" : "";
    }
    control = snapshot;
    writable = canWrite && control.connected;
    const receipt = control.map_action_receipt;
    if (pending?.id != null && receipt?.id === pending.id && ["submitted", "error"].includes(receipt.status)) {
      retryId = receipt.status === "error" && receipt.detail?.includes("尚未确认桥接同步") ? pending.requestId : null;
      outstanding.delete(run);
      pending = null;
      status.textContent = receipt.detail;
      report?.(receipt.detail, receipt.status === "error");
    }
    const task = control.chapter_plan?.map_task;
    // Receipt and heartbeat are separate reads. The request may still be
    // awaiting approval in the last heartbeat when the failure arrives.
    if (retryId && task && !task.requests?.some(r => r.id === retryId) &&
        !task.sync_pending?.some(r => r.id === retryId)) {
      retryId = null;
      status.textContent = "";
    }
    render();
  }

  async function send(kind, data) {
    if (!writable || pending) return;
    retryId = null;
    const action = pending = {owner: run, requestId: data.id};
    outstanding.set(run, action);
    status.textContent = "等待主控确认…";
    render();
    try {
      const result = await submit(run, kind, JSON.stringify(data));
      action.id = result.id;
      if (pending === action) changed();
    } catch (error) {
      outstanding.delete(action.owner);
      if (pending !== action) {
        report?.(action.owner + " · " + error.message, true);
        return;
      }
      pending = null;
      status.textContent = error.message;
      render();
    }
  }

  $("loadLiveMapCatalog").onclick = async () => {
    const owner = run;
    loading = true;
    render();
    try {
      const data = await readCatalog();
      if (owner !== run || data.run !== run) return;
      maps = data.maps;
      select.replaceChildren(new Option("请选择地图", ""), ...mapTaskOptions(maps));
      updateLiveMapTaskFields();
    } catch (e) {
      if (owner === run) status.textContent = e.message;
    } finally {
      if (owner === run) { loading = false; render(); }
    }
  };

  function updateLiveMapTaskFields() {
    const kind = $("liveMapTaskKind").value;
    const lobby = maps[$("liveMapTaskMap").value];
    $("liveMapTaskRoomField").hidden = kind !== "room";
    $("liveMapTaskProofField").hidden = kind !== "lobby" || lobby?.lobby_role !== "lobby";
    const choices = [new Option("按游戏通关登记", ""), new Option("收集大厅水晶心", "heart")];
    if (!$("liveMapTaskProofField").hidden) {
      maps.forEach((map, index) => {
        if (map.lobby_role === "heart_side" && map.lobby_sid === lobby.sid) {
          const name = map.name_zh || map.name || map.sid;
          choices.push(new Option(`通关 ${name} · ${map.side_label || map.side || map.mode}`, index));
        }
      });
    }
    $("liveMapTaskProof").replaceChildren(...choices);
    render();
  }

  select.onchange = $("liveMapTaskKind").onchange = updateLiveMapTaskFields;
  $("liveMapTaskRoom").onkeydown = e => { if (e.key === "Enter") e.preventDefault(); };
  $("appendLiveMapGoal").onclick = () => {
    const map = maps[select.value], task = control.chapter_plan?.map_task;
    if (!map || !task || !control.map_task_append_control) return;
    try {
      const goal = mapTaskGoal(map, $("liveMapTaskKind").value, $("liveMapTaskRoom").value);
      if (goal.kind === "lobby" && $("liveMapTaskProof").value) {
        const proof = $("liveMapTaskProof").value;
        const source = proof === "heart" ? map : maps[proof];
        goal.proof = { kind: proof === "heart" ? "heart" : "clear", map: { sid: source.sid, mode: source.mode } };
      }
      send("map_task_append", {goal, expected_total: task.total});
    } catch (e) { status.textContent = e.message; }
  };

  function render() {
    const task = control.chapter_plan?.map_task;
    box.hidden = !task;
    if (!task) return;
    let state = `目标 ${task.index + 1} / ${task.total}`;
    if (task.requests?.some(r => r.recovery)) state = "越界暂停，等待审批";
    else if (task.completed) state = "已达成";
    else if (task.index >= task.total) state = "目标已登记，等待游戏结算";
    else if (!task.started) state = "等待进入起点";
    else if (task.unverifiable) state += " · 等待大厅原生通关登记";
    $("mapTaskProgress").textContent = state + " · " + describeMapGoal(task.goal, task.name, task.side);
    const remaining = $("mapTaskRemaining");
    remaining.hidden = !task.remaining?.length;
    remaining.textContent = remaining.hidden ? "" : "后续目标：" + task.remaining.map(goal => describeMapGoal(goal, goal.name, goal.side)).join(" → ");
    if (!writable && control.private_hud_control) {
      $("mapTaskProgress").textContent += " · 请在专用 HUD 中审批或追加";
    }
    $("liveMapTaskEditor").hidden = !writable || !control.map_task_append_control;
    $("loadLiveMapCatalog").disabled = loading || !!pending;
    const invalid = $("liveMapTaskKind").value === "lobby" && select.value &&
        maps[select.value]?.lobby_role !== "lobby";
    $("appendLiveMapGoal").disabled = !select.value || invalid || loading || !!pending;
    $("liveMapTaskNote").textContent = invalid ? "完成 lobby 须选择大厅地图" : "";
    const list = $("mapTaskRequests");
    const requests = [...(task.requests || []), ...(task.sync_pending || [])];
    const signature = JSON.stringify([run, writable, !!pending, requests]);
    if (list.dataset.requests === signature) return;
    list.dataset.requests = signature;
    if (requests.length) box.open = true;
    list.replaceChildren(...requests.map(request => {
      const row = document.createElement("div");
      row.className = "controls control-buttons";
      const label = document.createElement("span");
      label.textContent = [request.name, request.map.sid, "mode " + request.map.mode, request.reason].join(" · ");
      row.append(label);
      if (request.sync_pending) label.textContent += request.state === "approved" ? " · 已批准，待同步" : " · 已拒绝，待同步";
      if (writable) {
        for (const approve of request.sync_pending ? [request.state === "approved"] : [true, false]) {
          const button = document.createElement("button");
          button.type = "button";
          button.className = "btn small";
          button.disabled = !!pending;
          button.textContent = request.sync_pending ? "重试同步" : approve ? "批准" : "拒绝";
          button.onclick = () => send("map_task_entry", {id: request.id, approve});
          row.append(button);
        }
      }
      return row;
    }));
  }
  return {update, pendingId: () => pending?.id};
}
