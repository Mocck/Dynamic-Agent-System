#!/usr/bin/env python3
"""
web_ui.py - Web UI for Agent Teams

Features:
- Real-time chat interface with agents
- Team management (create/switch teams)
- Context monitoring dashboard
- Session history viewer
- WebSocket support for live updates
"""

import json
import os
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

from flask import Flask, render_template, request, jsonify, session
from flask_socketio import SocketIO, emit, join_room, leave_room
from dotenv import load_dotenv

# Import agent modules
import agent_teams as agent_core
from agent_teams import (
    TEAM_BASE_DIR,
    SESSIONS_DIR,
    MULTI_TEAM,
    SESSION_MANAGER,
    context_mgr,
    estimate_tokens,
    microcompact_messages,
    compress_context_full,
    get_microcompact_stats,
    api_adapter,
    MODEL,
    TOOL_HANDLERS,
    SYSTEM,
    LEAD_TOOLS,
    truncate_output,
    save_session_messages,
    to_jsonable,
    sanitize_messages_for_api,
    switch_to_team,
    list_team_sessions_for_web,
    find_session_file,
    heartbeat_read_lead_inbox,
    heartbeat_check_teammates,
    get_broadcast_teammates,
    SKILL_LOADER,
)

load_dotenv(override=True)

app = Flask(__name__)
app.config['SECRET_KEY'] = os.getenv('FLASK_SECRET_KEY', 'dev-secret-key-change-in-production')
socketio = SocketIO(app, cors_allowed_origins="*", async_mode='threading')

# Global state
active_sessions: Dict[str, dict] = {}
agent_threads: Dict[str, threading.Thread] = {}
sid_sessions: Dict[str, list] = {}
_team_switch_lock = threading.Lock()

_heartbeat_active = False
_heartbeat_thread = None
_heartbeat_team_state = {}  # team_name -> {'members': [...], 'last_shutdown': bool}
WEB_CONTEXT_RECENT_MESSAGES = int(os.getenv("WEB_CONTEXT_RECENT_MESSAGES", "30"))
WEB_MAX_TOKENS = int(os.getenv("WEB_MAX_TOKENS", "8192"))
WEB_MAX_AGENT_TURNS = int(os.getenv("WEB_MAX_AGENT_TURNS", "100"))


def _team_managers_for(team_name: str):
    """Return known live TeammateManager instances for a team."""
    managers = []
    current_team = getattr(agent_core, 'TEAM', None)
    if getattr(current_team, 'team_name', None) == team_name:
        managers.append(current_team)
    for sess in list(active_sessions.values()):
        manager = getattr(sess, '_team', None)
        if getattr(manager, 'team_name', None) == team_name and manager not in managers:
            managers.append(manager)
    return managers


def _shutdown_team_managers(team_name: str, timeout: float = 5.0) -> list:
    """Gracefully stop all known teammate threads before deleting a team."""
    results = []
    for manager in _team_managers_for(team_name):
        try:
            manager.shutdown_all(timeout=timeout)
            results.append(f"shutdown {getattr(manager, 'team_name', team_name)}")
        except Exception as e:
            results.append(f"shutdown error: {e}")
    return results


def _broadcast_targets_for(team, bus) -> list:
    targets = [m.get("name") for m in getattr(team, 'config', {}).get("members", [])
               if m.get("name")]
    if not targets and getattr(bus, 'dir', None) and bus.dir.exists():
        targets = [f.stem for f in bus.dir.glob("*.jsonl")]
    return sorted(set(targets))


def _recent_messages_for_api(messages: list, keep_recent: int = WEB_CONTEXT_RECENT_MESSAGES) -> list:
    """Keep the saved session intact, but send only recent context to the model."""
    if len(messages) <= keep_recent:
        return sanitize_messages_for_api(messages)
    recent = sanitize_messages_for_api(messages[-keep_recent:])
    if not recent:
        return sanitize_messages_for_api(messages)
    return recent


def _cleanup_sid_sessions(sid: str):
    """Remove all active sessions belonging to a client SID."""
    old_sids = sid_sessions.pop(sid, [])
    for old_sid in old_sids:
        active_sessions.pop(old_sid, None)
    if old_sids:
        print(f"[web_ui] Cleaned up {len(old_sids)} old session(s) for {sid[:8]}...")


def _heartbeat_loop():
    """Heartbeat loop: scan inbox + teammate status every 5 seconds.
    
    Per ARCHITECTURE.md:
    - 扫描 .team/{team}/inbox/ 找 new messages → 注入 leader session
    - 队友全部完成 (shutdown) → 通知 leader
    """
    global _heartbeat_active
    _heartbeat_active = False
    tick = 0

    while True:
        time.sleep(5)
        tick += 1

        # Periodic alive log every ~60 seconds
        if tick % 12 == 0:
            active_count = len(active_sessions)
            print(f"[heartbeat] alive (tick={tick}, active_sessions={active_count}, "
                  f"tracked_teams={list(_heartbeat_team_state.keys())})")

        if not active_sessions:
            continue

        try:
            # Collect unique teams from active sessions
            team_sessions = {}
            for sid, sess in list(active_sessions.items()):
                tn = sess.team_name
                if tn not in team_sessions:
                    team_sessions[tn] = []
                team_sessions[tn].append((sid, sess))

            for team_name, sessions in team_sessions.items():
                if _heartbeat_active:
                    continue

                # 1. Check lead inbox for new messages
                inbox_msgs = heartbeat_read_lead_inbox(team_name)
                if inbox_msgs:
                    print(f"[heartbeat] {team_name}: {len(inbox_msgs)} inbox message(s) for lead")
                    for sid, sess in sessions:
                        if sess.is_processing:
                            continue
                        try:
                            with _team_switch_lock:
                                switch_to_team(team_name)
                            _heartbeat_active = True
                            sess.add_message("user",
                                "[Heartbeat] New inbox messages:\n" +
                                json.dumps(inbox_msgs, indent=2, ensure_ascii=False))
                            socketio.emit('agent_status', {
                                'session_id': sid,
                                'status': 'thinking',
                                'message': f'Processing {len(inbox_msgs)} inbox message(s)...'
                            }, room=sid)
                            try:
                                result = sess.process_query(
                                    "Read your inbox and respond to new messages.")
                                if result.get('error'):
                                    print(f"[heartbeat] Auto-process error: {result['error']}")
                            except Exception as e:
                                print(f"[heartbeat] Auto-process failed: {e}")
                            finally:
                                _heartbeat_active = False
                        except Exception as e:
                            print(f"[heartbeat] Error in heartbeat for {sid}: {e}")
                            _heartbeat_active = False
                    continue

                # 2. Check teammate status
                status = heartbeat_check_teammates(team_name)

                prev = _heartbeat_team_state.get(team_name, {})
                prev_members = {m['name']: m for m in prev.get('members', [])}

                if status.get('members'):
                    for m in status['members']:
                        prev_m = prev_members.get(m['name'])
                        if prev_m and prev_m.get('status') != m.get('status'):
                            print(f"[heartbeat] {team_name}/{m['name']}: "
                                  f"{prev_m['status']} → {m['status']}")
                            for sid, sess in sessions:
                                if sess.is_processing:
                                    continue
                                socketio.emit('agent_status', {
                                    'session_id': sid,
                                    'status': 'idle',
                                    'message': f"Teammate {m['name']}: {prev_m['status']} → {m['status']}"
                                }, room=sid)

                _heartbeat_team_state[team_name] = {
                    'members': status['members'],
                    'all_shutdown': status.get('all_shutdown', False)
                }

                if status.get('all_shutdown') and not prev.get('all_shutdown'):
                    for sid, sess in sessions:
                        if sess.is_processing:
                            continue
                        recently_active = (
                            sess.last_user_activity_at is not None and
                            time.time() - sess.last_user_activity_at < 300)
                        if not recently_active:
                            print(f"[heartbeat] {team_name}: All teammates shutdown, "
                                  f"session idle — skipping auto-process")
                            socketio.emit('agent_status', {
                                'session_id': sid,
                                'status': 'idle',
                                'message': 'All teammates finished. Send a message to check progress.'
                            }, room=sid)
                            continue
                        print(f"[heartbeat] {team_name}: All teammates shutdown, "
                              f"session active — auto-processing")
                        try:
                            with _team_switch_lock:
                                switch_to_team(team_name)
                            _heartbeat_active = True
                            sess.add_message("user",
                                "[Heartbeat] All teammates completed! Summarize their results.")
                            socketio.emit('agent_status', {
                                'session_id': sid,
                                'status': 'thinking',
                                'message': 'All teammates finished. Checking progress...'
                            }, room=sid)
                            try:
                                result = sess.process_query(
                                    "All teammates have completed their tasks. "
                                    "Read your inbox to gather their final outputs, "
                                    "then summarize what was accomplished.")
                                if result.get('error'):
                                    print(f"[heartbeat] Check progress error: {result['error']}")
                            except Exception as e:
                                print(f"[heartbeat] Check progress failed: {e}")
                            finally:
                                _heartbeat_active = False
                        except Exception as e:
                            print(f"[heartbeat] Error in shutdown check: {e}")
                            _heartbeat_active = False

        except Exception as e:
            import traceback
            print(f"[heartbeat] Loop iteration crashed: {e}")
            traceback.print_exc()
            # Reset active flag in case we crashed mid-processing
            _heartbeat_active = False


def start_heartbeat():
    """Start the heartbeat daemon thread."""
    global _heartbeat_thread
    if _heartbeat_thread and _heartbeat_thread.is_alive():
        return
    _heartbeat_thread = threading.Thread(target=_heartbeat_loop, daemon=True,
                                         name="heartbeat")
    _heartbeat_thread.start()
    print("[web_ui] Heartbeat thread started (every 5s)")


class WebAgentSession:
    """Manages a web-based agent session"""

    def __init__(self, session_id: str, team_name: str, user_id: str):
        self.session_id = session_id
        self.team_name = team_name
        self.user_id = user_id
        self.messages: List[dict] = []
        self.is_processing = False
        self.created_at = datetime.now()
        self._plan_done = False
        self.last_user_activity_at: Optional[float] = None

    def add_message(self, role: str, content):
        """Add a message to the session"""
        self.messages.append({
            "role": role,
            "content": content
        })

    def get_context_stats(self) -> dict:
        """Get context statistics"""
        token_count = estimate_tokens(self.messages)
        state = context_mgr.calculate_state(token_count)
        mc_stats = get_microcompact_stats()

        return {
            "token_count": token_count,
            "context_window": state["context_window"],
            "usage_ratio": state["usage_ratio"],
            "percent_left": state["percent_left"],
            "is_above_warning": state["is_above_warning"],
            "is_above_error": state["is_above_error"],
            "is_blocking": state["is_blocking"],
            "microcompact_stats": mc_stats,
            "message_count": len(self.messages)
        }

    def _plan_team(self, query: str):
        """System-level pre-planning: determine if task needs teammates.
        Called before the agent loop — not a tool visible to the user.
        """
        try:
            print(f"[web_ui] plan_team: calling for '{query[:60]}...'", flush=True)
            resp = api_adapter.create_message(
                messages=[{"role": "user", "content":
                    f"Analyze this task and decide if teammates are needed.\n\n"
                    f"Task: {query}\n\n"
                    f"Return ONLY valid JSON: {{\"need_team\": bool, \"team_name\": \"suggested_name\", \"reasoning\": \"...\", "
                    f"\"members\": [{{\"name\": \"...\", \"role\": \"...\"}}]}}"
                }],
                max_tokens=2000, temperature=0.3)
            text = ""
            for b in resp.content:
                if isinstance(b, dict) and b.get("type") == "text":
                    text += b.get("text", "")
                elif hasattr(b, "text"):
                    text += b.text
            start = text.find("{")
            end = text.rfind("}") + 1
            if start >= 0 and end > start:
                plan = json.loads(text[start:end])
                print(f"[web_ui] plan_team result: need_team={plan.get('need_team')}, "
                      f"members={[m.get('name') for m in plan.get('members', [])]}", flush=True)
                return plan
            print(f"[web_ui] plan_team: no valid JSON in response", flush=True)
        except Exception as e:
            print(f"[web_ui] plan_team error: {e}", flush=True)
        return None

    def process_query(self, query: str) -> dict:
        if self.is_processing:
            return {"error": "Already processing"}
        self.is_processing = True
        try:
            # Pre-planning: system-level team plan (once per session)
            if not self._plan_done and len(self.messages) <= 2:
                self._plan_done = True
                plan = self._plan_team(query)
                if plan and plan.get("need_team"):
                    tn = plan.get("team_name", "task_team")
                    members_desc = "\n".join(
                        f"  - {m['name']} ({m['role']})" for m in plan.get("members", []))
                    # System-level: force create + switch before LLM acts
                    if tn not in MULTI_TEAM.teams:
                        MULTI_TEAM.create_team(tn, plan.get("reasoning", "")[:100])
                    with _team_switch_lock:
                        switch_to_team(tn)
                        self._bus = agent_core.BUS
                        self._team = agent_core.TEAM
                        self._tasks = agent_core.TASKS
                    self._switch_session_team(tn)
                    query = (f"[PLAN] Already switched to team '{tn}'. "
                             f"{plan.get('reasoning', '')}\n\n"
                             f"Spawn these members:\n{members_desc}\n"
                             f"Then delegate tasks to them.\n\n{query}")
            team_dir = str(TEAM_BASE_DIR / self.team_name)
            self.add_message("user",
                f"[Always respond as the leader. You are NOT a teammate. "
                f"Do NOT switch teams or call recall_transcript unless asked. "
                f"Stay in team '{self.team_name}'. "
                f"Write ALL files to team directory: {team_dir}.\n\n{query}")
            socketio.emit('agent_status', {
                'session_id': self.session_id,
                'status': 'thinking',
                'message': 'Agent is processing...'
            }, room=self.session_id)

            with _team_switch_lock:
                switch_to_team(self.team_name)
                self._bus = agent_core.BUS
                self._team = agent_core.TEAM
                self._tasks = agent_core.TASKS

            completed = False
            for turn in range(WEB_MAX_AGENT_TURNS):
                self.messages[:], mc_stats = microcompact_messages(
                    self.messages, query_source='web_ui')
                token_count = estimate_tokens(self.messages)
                state = context_mgr.calculate_state(token_count)
                if state["is_blocking"]:
                    self.messages[:] = compress_context_full(
                        self.messages, agent_name="lead", query_source='autocompact')
                    context_mgr.on_compress_success(
                        token_count - estimate_tokens(self.messages))
                    continue
                if context_mgr.should_autocompact(token_count):
                    before = token_count
                    self.messages[:] = compress_context_full(
                        self.messages, agent_name="lead", query_source='autocompact')
                    after = estimate_tokens(self.messages)
                    context_mgr.on_compress_success(before - after)

                api_messages = _recent_messages_for_api(self.messages)
                api_token_count = estimate_tokens(api_messages)
                print(
                    f"[web_ui] API turn {turn + 1}: sending "
                    f"{len(api_messages)}/{len(self.messages)} messages, "
                    f"~{api_token_count}/{token_count} tokens, "
                    f"max_tokens={WEB_MAX_TOKENS}"
                )
                socketio.emit('agent_status', {
                    'session_id': self.session_id,
                    'status': 'thinking',
                    'message': f'Calling model with ~{api_token_count:,} tokens...'
                }, room=self.session_id)

                resp = None
                text = ""
                ctb = []
                stream_started = False
                api_start = time.time()
                if hasattr(api_adapter, 'stream_message'):
                    for et, ed in api_adapter.stream_message(
                            messages=api_messages, system=SYSTEM,
                            tools=LEAD_TOOLS, max_tokens=WEB_MAX_TOKENS,
                            temperature=0.7):
                        if et == 'text_chunk':
                            if not stream_started:
                                socketio.emit('stream_start', {
                                    'session_id': self.session_id
                                }, room=self.session_id)
                                stream_started = True
                            text += ed['text']
                            socketio.emit('stream_chunk', {
                                'session_id': self.session_id,
                                'text': ed['text']
                            }, room=self.session_id)
                        elif et == 'tool_start':
                            ctb.append({
                                "type": "tool_use",
                                "id": ed['id'],
                                "name": ed['name'],
                                "input_str": ""
                            })
                        elif et == 'tool_input_chunk' and ctb:
                            ctb[-1]['input_str'] += ed['partial_json']
                        elif et in ('final', 'fallback'):
                            resp = ed
                            break
                else:
                    resp = api_adapter.create_message(
                        messages=api_messages, system=SYSTEM,
                        tools=LEAD_TOOLS, max_tokens=WEB_MAX_TOKENS,
                        temperature=0.7)
                print(f"[web_ui] API turn {turn + 1}: response in {time.time() - api_start:.1f}s")

                ac = self._extract_response_content(resp, text, ctb)
                if ac:
                    self.add_message("assistant", ac)
                if stream_started:
                    socketio.emit('stream_end', {
                        'session_id': self.session_id,
                        'response': ac
                    }, room=self.session_id)

                tcs = self._extract_tool_calls(resp, ctb)
                is_final = not (
                    resp and getattr(resp, 'stop_reason', None) == "tool_use" and tcs)

                socketio.emit('agent_response', {
                    'session_id': self.session_id,
                    'response': ac,
                    'stats': self.get_context_stats(),
                    'is_final': is_final
                }, room=self.session_id)

                if is_final:
                    completed = True
                    break

                trs = self._execute_tools(tcs)
                self.add_message("user", trs)

            if not completed:
                socketio.emit('agent_response', {
                    'session_id': self.session_id,
                    'response': [{"type": "text", "text": "Reached the maximum tool loop limit. Please send the next message to continue."}],
                    'stats': self.get_context_stats(),
                    'is_final': True
                }, room=self.session_id)

            st = self.get_context_stats()
            if st["is_above_warning"]:
                socketio.emit('context_warning', {
                    'session_id': self.session_id,
                    'stats': st
                }, room=self.session_id)

            save_session_messages(
                self.messages, self.team_name, "lead",
                f"web session {self.session_id}")

            return {
                "success": True,
                "response": self.messages[-1]["content"] if self.messages else [],
                "stats": st
            }
        except Exception as e:
            import traceback
            traceback.print_exc()
            return {"error": str(e)}
        finally:
            self.is_processing = False

    def _extract_response_content(self, resp, text, ctb):
        ac = []
        if text:
            ac.append({"type": "text", "text": text})
        if ctb:
            for tb in ctb:
                try:
                    tb['input'] = json.loads(
                        tb.get('input_str', '')) if tb.get('input_str') else {}
                except Exception:
                    tb['input'] = {}
                tb.pop('input_str', None)
            ac.extend(ctb)
        if not ac and resp:
            for b in resp.content:
                if isinstance(b, dict):
                    if b.get('type') == 'text':
                        ac.append({"type": "text", "text": b.get('text', '')})
                    elif b.get('type') == 'tool_use':
                        ac.append({
                            "type": "tool_use",
                            "id": b.get('id', ''),
                            "name": b.get('name', ''),
                            "input": b.get('input', {})
                        })
                elif hasattr(b, 'text'):
                    ac.append({"type": "text", "text": b.text})
                elif hasattr(b, 'type') and b.type == 'tool_use':
                    ac.append({
                        "type": "tool_use",
                        "id": b.id,
                        "name": b.name,
                        "input": b.input
                    })
        return ac

    def _extract_tool_calls(self, resp, ctb):
        if ctb:
            return [{
                "id": tb["id"],
                "name": tb["name"],
                "input": tb.get("input", {})
            } for tb in ctb]
        if not resp:
            return []
        tcs = []
        for b in resp.content:
            bt = b.get("type") if isinstance(b, dict) else getattr(b, "type", None)
            if bt == "tool_use":
                tcs.append({
                    "id": b.get("id") if isinstance(b, dict) else getattr(b, "id", ""),
                    "name": b.get("name") if isinstance(b, dict) else getattr(b, "name", ""),
                    "input": b.get("input") if isinstance(b, dict) else getattr(b, "input", {})
                })
        return tcs

    def _execute_tools(self, tcs):
        import traceback as _tb
        trs = []
        for tc in tcs:
            socketio.emit('tool_status', {
                'session_id': self.session_id,
                'tool_name': tc["name"],
                'tool_id': tc["id"],
                'status': 'running',
                'input': tc["input"]
            }, room=self.session_id)
            try:
                r = self._run_tool(tc["name"], tc["input"])
            except Exception as e:
                r = f"Error: {e}\n{_tb.format_exc()}"
            rs = str(r)[:8000]
            socketio.emit('tool_status', {
                'session_id': self.session_id,
                'tool_name': tc["name"],
                'tool_id': tc["id"],
                'status': 'completed',
                'result': rs
            }, room=self.session_id)
            trs.append({
                "type": "tool_result",
                "tool_use_id": tc["id"],
                "content": rs
            })
        return trs

    def _run_tool(self, name, inp):
        """Execute a tool using the BUS/TEAM captured at query start (immune to heartbeat switches)."""
        bus = getattr(self, '_bus', agent_core.BUS)
        team = getattr(self, '_team', agent_core.TEAM)
        tasks = getattr(self, '_tasks', agent_core.TASKS)
        _tn = getattr(team, 'team_name', '???')
        print(f"[_run_tool] {name} using team={_tn} session={self.session_id}")

        if name == "send_message":
            target = inp["to"]
            if target != "lead":
                members = team.config.get("members", [])
                registered = any(m.get("name") == target for m in members)
                is_alive = (
                    target in getattr(team, 'threads', {}) and
                    team.threads[target].is_alive()
                )
                if not registered or not is_alive:
                    print(f"[web_ui] Auto-spawning {target} "
                          f"(registered={registered}, alive={is_alive})")
                    team.spawn(target, "teammate",
                        f"You are '{target}', a team member. Check your inbox "
                        f"regularly using read_inbox tool and respond to messages "
                        f"from the leader.")
            return bus.send("lead", target, inp["content"],
                            inp.get("msg_type", "message"))
        elif name == "read_inbox":
            return json.dumps(bus.read_inbox("lead"),
                              indent=2, ensure_ascii=False)
        elif name == "broadcast":
            members = _broadcast_targets_for(team, bus)
            return bus.broadcast("lead", inp["content"], members)
        elif name == "spawn_subagent":
            from agent_teams import run_subagent
            return run_subagent("lead", inp["prompt"], inp.get("description", ""))
        elif name == "spawn_teammate":
            return team.spawn(inp["name"], inp["role"], inp["prompt"])
        elif name == "list_team":
            return team.list_all()
        elif name == "list_skills":
            return SKILL_LOADER.get_descriptions()
        elif name == "alphaear_news_report":
            return agent_core.alphaear_news_report(
                inp.get("sources"),
                inp.get("include_polymarket", True),
                inp.get("market_limit", 10)
            )
        elif name == "run_skill_action":
            return agent_core.run_skill_action(
                inp["skill_name"],
                inp["action"],
                inp.get("args", {})
            )
        elif name == "task_create":
            return tasks.create(inp["subject"], inp.get("description", ""),
                                inp.get("owner", ""))
        elif name == "task_update":
            return tasks.update(inp["task_id"], inp.get("status"),
                                inp.get("owner"), inp.get("addBlockedBy"),
                                inp.get("addBlocks"))
        elif name == "task_list":
            return tasks.list_all()
        elif name == "task_get":
            return tasks.get(inp["task_id"])
        elif name == "save_session":
            session_id = save_session_messages(
                self.messages, self.team_name, "lead",
                inp.get("description", f"web session {self.session_id}"))
            return f"Saved session: {session_id}"
        elif name == "list_sessions":
            return json.dumps(
                SESSION_MANAGER.list_sessions(
                    team_name=self.team_name,
                    limit=inp.get("limit", 10)),
                indent=2, ensure_ascii=False)
        elif name == "switch_team":
            old_team = self.team_name
            with _team_switch_lock:
                result = switch_to_team(inp["team_name"])
                self.team_name = inp["team_name"]
                self._bus = agent_core.BUS
                self._team = agent_core.TEAM
                self._tasks = agent_core.TASKS
            if self.team_name != old_team:
                self._switch_session_team(self.team_name)
            return result

        elif name == "create_team":
            old_team = self.team_name
            with _team_switch_lock:
                result = TOOL_HANDLERS.get("create_team")(**inp)
                if hasattr(agent_core.TEAM, 'team_name'):
                    self.team_name = agent_core.TEAM.team_name
                    self._bus = agent_core.BUS
                    self._team = agent_core.TEAM
                    self._tasks = agent_core.TASKS
            if self.team_name != old_team:
                self._switch_session_team(self.team_name)
            return result

        handler = TOOL_HANDLERS.get(name)
        if handler:
            return handler(**inp)
        return f"Unknown tool: {name}"

    def _switch_session_team(self, new_team_name: str):
        """Cleanly switch this session to a new team: save old, create new."""
        old_team = self.team_name
        if old_team == new_team_name:
            return
        if self.messages:
            save_session_messages(self.messages, old_team, "lead",
                                  f"pre-switch {self.session_id}")
        old_sid = self.session_id
        self.team_name = new_team_name
        self.session_id = f"web_{int(time.time())}_{old_sid[-8:]}"
        self.messages = []
        self.created_at = datetime.now()
        active_sessions.pop(old_sid, None)
        active_sessions[self.session_id] = self
        event_data = {
            'session_id': self.session_id,
            'old_session_id': old_sid,
            'team_name': new_team_name
        }
        socketio.emit('team_changed', event_data, room=old_sid)
        join_room(self.session_id)
        socketio.emit('team_changed', event_data, room=self.session_id)
        leave_room(old_sid)


# Flask routes
@app.route('/')
def index():
    """Main page"""
    return render_template('index.html')


@app.route('/api/teams', methods=['GET'])
def get_teams():
    """Get all teams"""
    teams = MULTI_TEAM.list_teams()
    return jsonify({"teams": teams})


@app.route('/api/teams', methods=['POST'])
def create_team():
    """Create a new team"""
    data = request.json
    team_name = data.get('name')
    description = data.get('description', '')

    if not team_name:
        return jsonify({"error": "Team name is required"}), 400

    try:
        MULTI_TEAM.create_team(team_name, description)
        return jsonify({"success": True, "team_name": team_name})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/api/sessions', methods=['GET'])
def get_sessions():
    """Get all sessions (active web + global saved + all team-specific)"""
    sessions_data = []

    # Get active web sessions
    for sid, sess in active_sessions.items():
        sessions_data.append({
            "session_id": sid,
            "team_name": sess.team_name,
            "user_id": sess.user_id,
            "created_at": sess.created_at.isoformat(),
            "message_count": len(sess.messages),
            "is_processing": sess.is_processing,
            "source": "web"
        })

    # Get global saved sessions
    try:
        global_sessions = SESSION_MANAGER.list_sessions(limit=50)
        for saved in global_sessions:
            metadata = saved.get("metadata", {})
            sessions_data.append({
                "session_id": saved.get("session_id", "unknown"),
                "team_name": metadata.get("team_name", "unknown"),
                "user_id": metadata.get("agent_name", "unknown"),
                "created_at": datetime.fromtimestamp(saved.get("created_at", 0)).isoformat(),
                "message_count": saved.get("message_count", 0),
                "is_processing": False,
                "source": "saved"
            })
    except Exception as e:
        print(f"[web_ui] Error loading global saved sessions: {e}")

    # Get team-specific sessions from all teams
    try:
        for team in MULTI_TEAM.teams:
            team_sessions = list_team_sessions_for_web(team, limit=30)
            for ts in team_sessions:
                if not any(s.get("session_id") == ts["session_id"] for s in sessions_data):
                    sessions_data.append({
                        "session_id": ts["session_id"],
                        "team_name": ts.get("metadata", {}).get("team_name", team),
                        "user_id": ts.get("metadata", {}).get("agent_name", "unknown"),
                        "created_at": datetime.fromtimestamp(ts.get("created_at", 0)).isoformat(),
                        "message_count": ts.get("message_count", 0),
                        "is_processing": False,
                        "source": "team"
                    })
    except Exception as e:
        print(f"[web_ui] Error loading team sessions: {e}")

    # Deduplicate by session_id, keep newest
    seen = {}
    for s in sessions_data:
        sid = s["session_id"]
        if sid not in seen or s.get("created_at", "") > seen[sid].get("created_at", ""):
            seen[sid] = s

    return jsonify({"sessions": list(seen.values())})


@app.route('/api/teams/<team_name>/latest_session', methods=['GET'])
def get_latest_session(team_name: str):
    """Get the latest session for a team (team-specific dir first, then global)"""
    try:
        sessions = list_team_sessions_for_web(team_name, limit=1)

        if not sessions:
            return jsonify({"error": "No sessions found for this team"}), 404

        latest = sessions[0]
        session_id = latest["session_id"]

        file_path, session_data = find_session_file(session_id)
        if not session_data:
            return jsonify({"error": "Session data not found"}), 404

        messages = session_data.get("messages", [])
        token_count = estimate_tokens(messages)
        state = context_mgr.calculate_state(token_count)

        return jsonify({
            "success": True,
            "session_id": session_id,
            "messages": messages,
            "metadata": session_data.get("metadata", {}),
            "stats": {
                "token_count": token_count,
                "context_window": state["context_window"],
                "usage_ratio": state["usage_ratio"],
                "percent_left": state["percent_left"],
                "is_above_warning": state["is_above_warning"],
                "is_above_error": state["is_above_error"],
                "is_blocking": state["is_blocking"],
                "message_count": len(messages)
            }
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/api/teams/<team_name>/sessions', methods=['GET'])
def get_team_sessions(team_name: str):
    """Get all sessions for a specific team (global + team-specific directory)"""
    try:
        sessions_data = []

        # Get active web sessions for this team
        for sid, sess in active_sessions.items():
            if sess.team_name == team_name:
                sessions_data.append({
                    "session_id": sid,
                    "team_name": sess.team_name,
                    "user_id": sess.user_id,
                    "created_at": sess.created_at.isoformat(),
                    "message_count": len(sess.messages),
                    "is_processing": sess.is_processing,
                    "source": "web"
                })

        # Get saved sessions from both global and team-specific locations
        try:
            team_sessions = list_team_sessions_for_web(team_name, limit=50)
            sessions_data.extend(team_sessions)
        except Exception as e:
            print(f"[web_ui] Error listing team sessions from disk: {e}")

        # Sort by created_at descending, convert timestamps to isoformat
        for s in sessions_data:
            if isinstance(s.get("created_at"), (int, float)):
                s["created_at"] = datetime.fromtimestamp(s["created_at"]).isoformat()
        sessions_data.sort(key=lambda x: x.get("created_at", ""), reverse=True)

        return jsonify({"sessions": sessions_data})
    except Exception as e:
        print(f"[web_ui] Error loading team sessions: {e}")
        return jsonify({"sessions": [], "error": str(e)})


@app.route('/api/teams/<team_name>/members', methods=['GET'])
def get_team_members(team_name: str):
    """Get team members with status"""
    try:
        config_path = TEAM_BASE_DIR / team_name / "config.json"
        if config_path.exists():
            team_config = json.loads(config_path.read_text(encoding='utf-8'))
            MULTI_TEAM.teams[team_name] = team_config
        else:
            team_config = MULTI_TEAM.get_team(team_name)
        if not team_config:
            return jsonify({"success": True, "members": []})
        members = []
        managers = _team_managers_for(team_name)
        for m in team_config.get("members", []):
            is_alive = any(
                hasattr(manager, 'threads') and
                m["name"] in manager.threads and
                manager.threads[m["name"]].is_alive()
                for manager in managers
            )
            members.append({
                "name": m["name"],
                "role": m.get("role", ""),
                "status": m.get("status", "unknown"),
                "is_alive": is_alive
            })
        return jsonify({"success": True, "members": members})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)})


@app.route('/api/teams/<team_name>', methods=['DELETE'])
def delete_team_route(team_name: str):
    """Delete a team"""
    try:
        if team_name not in MULTI_TEAM.teams:
            return jsonify({"error": "Team not found"}), 404
        shutdown_results = _shutdown_team_managers(team_name, timeout=5.0)
        if getattr(agent_core.TEAM, 'team_name', None) == team_name:
            fallback = next((name for name in MULTI_TEAM.teams if name != team_name), None)
            if not fallback:
                fallback = "default" if team_name != "default" else "default_recreated"
                MULTI_TEAM.create_team(fallback, "Auto-created fallback team")
            with _team_switch_lock:
                switch_to_team(fallback)
        MULTI_TEAM.delete_team(team_name)
        for sid, sess in list(active_sessions.items()):
            if sess.team_name == team_name:
                active_sessions.pop(sid, None)
        return jsonify({
            "success": True,
            "message": f"Team '{team_name}' deleted",
            "shutdown": shutdown_results
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/api/teams/<team_name>/members/<member_name>', methods=['DELETE'])
def dismiss_member_route(team_name: str, member_name: str):
    """Dismiss a team member: remove from config + stop thread if active"""
    try:
        config_path = TEAM_BASE_DIR / team_name / "config.json"
        if not config_path.exists():
            return jsonify({"error": "Team not found"}), 404

        config = json.loads(config_path.read_text(encoding='utf-8'))
        members = config.get("members", [])
        new_members = [m for m in members if m.get("name") != member_name]

        if len(new_members) == len(members):
            return jsonify({"error": f"Member '{member_name}' not found"}), 404

        for manager in _team_managers_for(team_name):
            if hasattr(manager, 'shutdown') and member_name in getattr(manager, 'stop_events', {}):
                manager.shutdown(member_name, timeout=5.0)

        config["members"] = new_members
        config_path.write_text(json.dumps(config, indent=2, ensure_ascii=False), encoding='utf-8')
        if team_name in MULTI_TEAM.teams:
            MULTI_TEAM.teams[team_name]["members"] = new_members
        for manager in _team_managers_for(team_name):
            if hasattr(manager, 'config'):
                manager.config["members"] = [
                    m for m in manager.config.get("members", [])
                    if m.get("name") != member_name
                ]

        return jsonify({"success": True, "message": f"Dismissed '{member_name}'"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/api/sessions/<session_id>/stats', methods=['GET'])
def get_session_stats(session_id: str):
    """Get session statistics"""
    sess = active_sessions.get(session_id)
    if not sess:
        return jsonify({"error": "Session not found"}), 404

    return jsonify(sess.get_context_stats())


@app.route('/api/sessions/<session_id>/messages', methods=['GET'])
def get_session_messages(session_id: str):
    """Get session messages"""
    sess = active_sessions.get(session_id)
    if not sess:
        return jsonify({"error": "Session not found"}), 404

    return jsonify({
        "success": True,
        "session_id": session_id,
        "messages": sess.messages,
        "message_count": len(sess.messages)
    })


@app.route('/api/sessions/<session_id>/load', methods=['GET'])
def load_session_route(session_id: str):
    """Load a saved session from disk (searches global + team directories)"""
    try:
        file_path, session_data = find_session_file(session_id)
        if not session_data:
            return jsonify({"error": "Session not found"}), 404

        messages = session_data.get("messages", [])
        token_count = estimate_tokens(messages)
        state = context_mgr.calculate_state(token_count)

        return jsonify({
            "success": True,
            "session_id": session_id,
            "messages": messages,
            "metadata": session_data.get("metadata", {}),
            "stats": {
                "token_count": token_count,
                "context_window": state["context_window"],
                "usage_ratio": state["usage_ratio"],
                "percent_left": state["percent_left"],
                "is_above_warning": state["is_above_warning"],
                "is_above_error": state["is_above_error"],
                "is_blocking": state["is_blocking"],
                "message_count": len(messages)
            }
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/api/sessions/<session_id>/activate', methods=['POST'])
def activate_session(session_id: str):
    """Activate a saved session for chatting (searches global + team directories)"""
    try:
        if session_id in active_sessions:
            return jsonify({"success": True, "message": "Session already active"})

        file_path, session_data = find_session_file(session_id)
        if not session_data:
            return jsonify({"error": "Session not found"}), 404

        metadata = session_data.get("metadata", {})
        team_name = metadata.get("team_name", "default")
        user_id = metadata.get("agent_name", "web_user")

        # Remove old sessions for the same team (keep only 1 active per team)
        to_remove = [sid for sid, s in active_sessions.items()
                     if s.team_name == team_name and sid != session_id]
        for old_sid in to_remove:
            active_sessions.pop(old_sid, None)
        if to_remove:
            print(f"[web_ui] Replaced {len(to_remove)} old session(s) for team '{team_name}'")

        sess = WebAgentSession(session_id, team_name, user_id)
        sess.messages = session_data.get("messages", [])
        sess._plan_done = True  # loaded from history, don't re-plan

        active_sessions[session_id] = sess

        return jsonify({
            "success": True,
            "message": "Session activated",
            "stats": sess.get_context_stats()
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/api/skills', methods=['GET'])
def get_skills():
    """Get all available skills from SKILL_LOADER"""
    try:
        skills = []
        for name, skill in SKILL_LOADER.skills.items():
            meta = skill.get("meta", {})
            skills.append({
                "name": name,
                "description": meta.get("description", "No description"),
                "version": meta.get("version", "1.0"),
                "author": meta.get("author", "Agent Teams")
            })
        return jsonify({"skills": skills})
    except Exception as e:
        print(f"[web_ui] Error loading skills: {e}")
        return jsonify({"skills": [], "error": str(e)})


@app.route('/api/sessions/<session_id>/compact', methods=['POST'])
def compact_session(session_id: str):
    """Manually compact session context"""
    sess = active_sessions.get(session_id)
    if not sess:
        return jsonify({"error": "Session not found"}), 404

    try:
        before = estimate_tokens(sess.messages)

        # Try micro-compact first
        sess.messages[:], mc_stats = microcompact_messages(sess.messages, query_source='manual')
        after_mc = estimate_tokens(sess.messages)

        # If still above threshold, do full compact
        state = context_mgr.calculate_state(after_mc)
        if state["is_above_auto"]:
            sess.messages[:] = compress_context_full(sess.messages, agent_name="lead", query_source='manual')
            after_full = estimate_tokens(sess.messages)
            context_mgr.on_compress_success(after_mc - after_full)

        final_tokens = estimate_tokens(sess.messages)
        reduction = 100 - int(final_tokens / before * 100) if before > 0 else 0

        # Explain if no reduction (below threshold + no old tools to compact)
        if reduction == 0 and not state["is_above_auto"]:
            msg = (f"No compaction needed: {final_tokens:,}/{state['context_window']:,} tokens "
                   f"({state['percent_left']}% remaining). "
                   f"Full compact only triggers above {int(context_mgr.auto_compact_threshold*100)}%.")
            return jsonify({"success": True, "before": before, "after": final_tokens,
                           "reduction_percent": reduction, "stats": sess.get_context_stats(),
                           "message": msg})

        # Auto-save after compaction (ARCH §5)
        save_session_messages(
            sess.messages, sess.team_name, "lead",
            f"compacted {sess.session_id}")

        return jsonify({
            "success": True,
            "before": before,
            "after": final_tokens,
            "reduction_percent": reduction,
            "stats": sess.get_context_stats()
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/api/teams/<team_name>/inbox', methods=['GET'])
def get_team_inbox(team_name: str):
    """Read lead's inbox for a team"""
    try:
        msgs = heartbeat_read_lead_inbox(team_name)
        return jsonify({"success": True, "messages": msgs, "count": len(msgs)})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)})


@app.route('/api/info', methods=['GET'])
def get_info():
    """Get system information"""
    return jsonify({
        "model": MODEL,
        "api_type": api_adapter.api_type if api_adapter else "unknown",
        "teams_dir": str(TEAM_BASE_DIR),
        "sessions_dir": str(SESSIONS_DIR),
        "context_window": context_mgr.context_window,
        "active_sessions": len(active_sessions)
    })


# WebSocket events
@socketio.on('connect')
def handle_connect():
    """Handle client connection"""
    print(f"Client connected: {request.sid}")
    emit('connected', {'message': 'Connected to agent server'})


@socketio.on('disconnect')
def handle_disconnect():
    """Handle client disconnection"""
    print(f"Client disconnected: {request.sid}")


@socketio.on('create_session')
def handle_create_session(data):
    """Create a new agent session"""
    team_name = data.get('team_name', 'default')
    user_id = data.get('user_id', 'anonymous')
    session_id = f"web_{int(time.time())}_{request.sid[:8]}"

    # Remove old sessions for this client (only 1 active at a time)
    _cleanup_sid_sessions(request.sid)

    # Create session
    sess = WebAgentSession(session_id, team_name, user_id)
    active_sessions[session_id] = sess
    sid_sessions.setdefault(request.sid, []).append(session_id)

    # Join room for this session
    join_room(session_id)

    emit('session_created', {
        'session_id': session_id,
        'team_name': team_name,
        'stats': sess.get_context_stats()
    })


@socketio.on('send_message')
def handle_send_message(data):
    """Handle user message"""
    session_id = data.get('session_id')
    message = data.get('message')

    print(f"[web_ui] Received send_message: session_id={session_id}, message={message[:50] if message else None}...")

    if not session_id or not message:
        print(f"[web_ui] Invalid request: session_id={session_id}, message={message}")
        emit('error', {'message': 'Invalid request'})
        return

    sess = active_sessions.get(session_id)
    if not sess:
        print(f"[web_ui] Session not found: {session_id}")
        print(f"[web_ui] Active sessions: {list(active_sessions.keys())}")
        emit('error', {'message': 'Session not found. Please create a new session.'})
        return

    print(f"[web_ui] Processing message in session {session_id}")
    sess.last_user_activity_at = time.time()

    # Process in background thread (process_query handles all emits internally)
    def process_in_background():
        try:
            print(f"[web_ui] Starting background processing for {session_id}")
            result = sess.process_query(message)

            if result.get('error'):
                print(f"[web_ui] Error processing message: {result['error']}")
                socketio.emit('error', {
                    'session_id': session_id,
                    'message': result['error']
                }, room=session_id)
        except Exception as e:
            print(f"[web_ui] Exception in background processing: {e}")
            import traceback
            traceback.print_exc()
            socketio.emit('error', {
                'session_id': session_id,
                'message': f'Processing error: {str(e)}'
            }, room=session_id)

    thread = threading.Thread(target=process_in_background, daemon=True)
    thread.start()
    print(f"[web_ui] Background thread started")

    # Acknowledge receipt
    emit('message_received', {'session_id': session_id})


@socketio.on('join_session')
def handle_join_session(data):
    """Join a session room"""
    session_id = data.get('session_id')

    if not session_id:
        emit('error', {'message': 'Invalid session ID'})
        return

    print(f"[web_ui] Client {request.sid} joining session room: {session_id}")
    join_room(session_id)

    emit('joined_session', {'session_id': session_id})


@socketio.on('leave_session')
def handle_leave_session(data):
    """Leave a session"""
    session_id = data.get('session_id')

    if session_id:
        print(f"[web_ui] Client {request.sid} leaving session room: {session_id}")
        leave_room(session_id)

    emit('left_session', {'session_id': session_id})


@socketio.on('reset_processing')
def handle_reset_processing(data):
    """Force-reset is_processing on a stuck session"""
    session_id = data.get('session_id')
    sess = active_sessions.get(session_id)
    if sess:
        sess.is_processing = False
        print(f"[web_ui] Force-reset processing for {session_id}")


@socketio.on('get_stats')
def handle_get_stats(data):
    """Get session statistics"""
    session_id = data.get('session_id')
    sess = active_sessions.get(session_id)

    if not sess:
        emit('error', {'message': 'Session not found'})
        return

    emit('stats_update', {
        'session_id': session_id,
        'stats': sess.get_context_stats()
    })


def initialize_app():
    """Initialize application and load existing data"""
    print("=" * 80)
    print("Agent Teams Web UI")
    print("=" * 80)
    print(f"Model: {MODEL}")
    print(f"Teams directory: {TEAM_BASE_DIR}")
    print(f"Sessions directory: {SESSIONS_DIR}")
    print("=" * 80)

    # Ensure directories exist
    TEAM_BASE_DIR.mkdir(parents=True, exist_ok=True)
    SESSIONS_DIR.mkdir(parents=True, exist_ok=True)

    # Load existing teams and reset stale member statuses
    teams = MULTI_TEAM.list_teams()
    print(f"\n📁 Loaded {len(teams)} teams:")
    for team in teams:
        print(f"  - {team['team_name']}: {team['description']}")
        # Reset all members to shutdown — no threads survive restart
        config_path = TEAM_BASE_DIR / team['team_name'] / "config.json"
        try:
            config = json.loads(config_path.read_text(encoding='utf-8'))
            changed = False
            for m in config.get("members", []):
                if m.get("status") not in ("shutdown", "error", "unknown"):
                    m["status"] = "shutdown"
                    changed = True
            if changed:
                config_path.write_text(json.dumps(config, indent=2, ensure_ascii=False), encoding='utf-8')
                print(f"    ↳ Reset {sum(1 for m in config['members'] if m['status']=='shutdown')} member(s) to shutdown")
        except Exception:
            pass

    # Load existing sessions
    sessions = SESSION_MANAGER.list_sessions()
    print(f"\n💾 Found {len(sessions)} saved sessions")

    # Start heartbeat
    start_heartbeat()

    print("\n" + "=" * 80)
    print("Starting server on http://localhost:5000")
    print("Press Ctrl+C to stop\n")


if __name__ == '__main__':
    initialize_app()
    socketio.run(app, host='0.0.0.0', port=5000, debug=False, allow_unsafe_werkzeug=True)
