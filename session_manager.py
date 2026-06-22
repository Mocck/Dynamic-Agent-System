"""
session_manager.py - 会话管理器
管理对话历史的保存、加载和搜索
"""

import json
import time
from pathlib import Path
from typing import List, Dict, Optional
from datetime import datetime


class SessionManager:
    """会话管理器"""

    def __init__(self, sessions_dir: Path):
        """
        初始化会话管理器

        Args:
            sessions_dir: 会话存储目录
        """
        self.sessions_dir = Path(sessions_dir)
        self.sessions_dir.mkdir(parents=True, exist_ok=True)

    def save_session(
        self,
        session_id: str,
        messages: List[Dict],
        metadata: Optional[Dict] = None
    ) -> str:
        """
        保存会话

        Args:
            session_id: 会话 ID（如果为空则自动生成）
            messages: 消息列表
            metadata: 元数据

        Returns:
            会话 ID
        """
        if not session_id:
            # 生成会话 ID
            timestamp = int(time.time())
            session_id = f"session_{timestamp}_{hex(hash(str(messages)))[2:10]}"

        session_file = self.sessions_dir / f"{session_id}.json"

        session_data = {
            "session_id": session_id,
            "created_at": time.time(),
            "messages": messages,
            "metadata": metadata or {}
        }

        with open(session_file, 'w', encoding='utf-8') as f:
            json.dump(session_data, f, indent=2, ensure_ascii=False)

        print(f"[SessionManager] Saved session: {session_id} ({len(messages)} messages)")
        return session_id

    def load_session(self, session_id: str) -> Optional[Dict]:
        """
        加载会话

        Args:
            session_id: 会话 ID

        Returns:
            会话数据或 None
        """
        session_file = self.sessions_dir / f"{session_id}.json"

        if not session_file.exists():
            print(f"[SessionManager] Session not found: {session_id}")
            return None

        with open(session_file, 'r', encoding='utf-8') as f:
            session_data = json.load(f)

        messages = session_data.get("messages", [])
        print(f"[SessionManager] Loaded session: {session_id} ({len(messages)} messages)")
        return session_data

    def list_sessions(
        self,
        team_name: Optional[str] = None,
        agent_name: Optional[str] = None,
        limit: int = 10
    ) -> List[Dict]:
        """
        列出会话

        Args:
            team_name: 团队名称（可选）
            agent_name: Agent 名称（可选）
            limit: 最大返回数量

        Returns:
            会话列表
        """
        sessions = []

        for session_file in self.sessions_dir.glob("*.json"):
            try:
                with open(session_file, 'r', encoding='utf-8') as f:
                    session_data = json.load(f)

                # 过滤团队
                if team_name:
                    session_team = session_data.get("metadata", {}).get("team_name")
                    if session_team != team_name:
                        continue

                # 过滤 agent
                if agent_name:
                    session_agent = session_data.get("metadata", {}).get("agent_name")
                    if session_agent != agent_name:
                        continue

                sessions.append({
                    "session_id": session_data["session_id"],
                    "created_at": session_data["created_at"],
                    "message_count": len(session_data.get("messages", [])),
                    "metadata": session_data.get("metadata", {})
                })
            except Exception as e:
                print(f"[SessionManager] Error reading {session_file}: {e}")
                continue

        # 按时间排序
        sessions.sort(key=lambda x: x["created_at"], reverse=True)

        return sessions[:limit]

    def search_sessions(self, query: str) -> List[Dict]:
        """
        搜索会话

        Args:
            query: 搜索关键词

        Returns:
            匹配的会话列表
        """
        results = []

        for session_file in self.sessions_dir.glob("*.json"):
            try:
                with open(session_file, 'r', encoding='utf-8') as f:
                    session_data = json.load(f)

                # 搜索消息内容
                messages = session_data.get("messages", [])
                for msg in messages:
                    content = str(msg.get("content", ""))
                    if query.lower() in content.lower():
                        results.append({
                            "session_id": session_data["session_id"],
                            "created_at": session_data["created_at"],
                            "message_count": len(messages),
                            "metadata": session_data.get("metadata", {})
                        })
                        break
            except Exception as e:
                print(f"[SessionManager] Error searching {session_file}: {e}")
                continue

        # 按时间排序
        results.sort(key=lambda x: x["created_at"], reverse=True)

        return results

    def delete_session(self, session_id: str) -> bool:
        """
        删除会话

        Args:
            session_id: 会话 ID

        Returns:
            是否成功
        """
        session_file = self.sessions_dir / f"{session_id}.json"

        if not session_file.exists():
            print(f"[SessionManager] Session not found: {session_id}")
            return False

        session_file.unlink()
        print(f"[SessionManager] Deleted session: {session_id}")
        return True
