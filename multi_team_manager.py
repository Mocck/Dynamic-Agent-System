"""
multi_team_manager.py - 多团队管理器
管理多个团队的创建、切换和配置
"""

import json
import time
from pathlib import Path
from typing import Dict, List, Optional


class MultiTeamManager:
    """多团队管理器"""

    def __init__(self, team_base_dir: Path):
        """
        初始化多团队管理器

        Args:
            team_base_dir: 团队基础目录
        """
        self.team_base_dir = Path(team_base_dir)
        self.team_base_dir.mkdir(parents=True, exist_ok=True)
        self.teams: Dict[str, Dict] = {}
        self._load_teams()

    def _load_teams(self):
        """加载所有团队配置"""
        for team_dir in self.team_base_dir.iterdir():
            if not team_dir.is_dir():
                continue

            config_file = team_dir / "config.json"
            if not config_file.exists():
                continue

            try:
                with open(config_file, 'r', encoding='utf-8') as f:
                    config = json.load(f)
                    team_name = config.get("team_name", team_dir.name)
                    self.teams[team_name] = config
                    print(f"[MultiTeamManager] Loaded team: {team_name}")
            except Exception as e:
                print(f"[MultiTeamManager] Error loading team {team_dir.name}: {e}")

    def create_team(
        self,
        team_name: Optional[str] = None,
        description: str = ""
    ) -> str:
        """
        创建新团队

        Args:
            team_name: 团队名称（如果为空则自动生成）
            description: 团队描述

        Returns:
            团队名称
        """
        if not team_name:
            # 自动生成团队名称
            timestamp = int(time.time())
            team_name = f"team_{timestamp}"

        # 检查是否已存在
        if team_name in self.teams:
            print(f"[MultiTeamManager] Team already exists: {team_name}")
            return team_name

        # 创建团队目录
        team_dir = self.team_base_dir / team_name
        team_dir.mkdir(parents=True, exist_ok=True)

        # 创建子目录
        (team_dir / "inbox").mkdir(exist_ok=True)
        (team_dir / ".sessions").mkdir(exist_ok=True)

        # 创建配置文件
        config = {
            "team_name": team_name,
            "members": [],
            "created_at": time.time(),
            "description": description
        }

        config_file = team_dir / "config.json"
        with open(config_file, 'w', encoding='utf-8') as f:
            json.dump(config, f, indent=2, ensure_ascii=False)

        self.teams[team_name] = config
        print(f"[MultiTeamManager] Created team: {team_name}")
        return team_name

    def get_team(self, team_name: str) -> Optional[Dict]:
        """
        获取团队配置

        Args:
            team_name: 团队名称

        Returns:
            团队配置或 None
        """
        return self.teams.get(team_name)

    def list_teams(self) -> List[Dict]:
        """
        列出所有团队

        Returns:
            团队列表
        """
        teams = []
        for team_name, config in self.teams.items():
            teams.append({
                "team_name": team_name,
                "description": config.get("description", ""),
                "member_count": len(config.get("members", [])),
                "created_at": config.get("created_at", 0)
            })

        # 按创建时间排序
        teams.sort(key=lambda x: x["created_at"], reverse=True)
        return teams

    def update_team_config(self, team_name: str, config: Dict):
        """
        更新团队配置

        Args:
            team_name: 团队名称
            config: 新配置
        """
        if team_name not in self.teams:
            print(f"[MultiTeamManager] Team not found: {team_name}")
            return

        # 保存到文件
        team_dir = self.team_base_dir / team_name
        config_file = team_dir / "config.json"

        with open(config_file, 'w', encoding='utf-8') as f:
            json.dump(config, f, indent=2, ensure_ascii=False)

        self.teams[team_name] = config
        print(f"[MultiTeamManager] Updated team config: {team_name}")

    def delete_team(self, team_name: str) -> bool:
        """
        删除团队

        Args:
            team_name: 团队名称

        Returns:
            是否成功
        """
        if team_name not in self.teams:
            print(f"[MultiTeamManager] Team not found: {team_name}")
            return False

        # 删除团队目录
        team_dir = self.team_base_dir / team_name
        if team_dir.exists():
            import shutil
            shutil.rmtree(team_dir)

        del self.teams[team_name]
        print(f"[MultiTeamManager] Deleted team: {team_name}")
        return True

    def get_team_dir(self, team_name: str) -> Path:
        """
        获取团队目录

        Args:
            team_name: 团队名称

        Returns:
            团队目录路径
        """
        return self.team_base_dir / team_name

    def get_inbox_dir(self, team_name: str) -> Path:
        """
        获取团队收件箱目录

        Args:
            team_name: 团队名称

        Returns:
            收件箱目录路径
        """
        return self.get_team_dir(team_name) / "inbox"

    def get_sessions_dir(self, team_name: str) -> Path:
        """
        获取团队会话目录

        Args:
            team_name: 团队名称

        Returns:
            会话目录路径
        """
        return self.get_team_dir(team_name) / ".sessions"
