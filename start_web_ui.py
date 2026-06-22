#!/usr/bin/env python3
"""
启动 Agent Teams Web UI 的快速脚本
"""

import os
import sys
from pathlib import Path

# 添加当前目录到 Python 路径
sys.path.insert(0, str(Path(__file__).parent))

def check_dependencies():
    """检查依赖是否已安装"""
    required = ['flask', 'flask_socketio', 'anthropic', 'dotenv']
    missing = []

    for package in required:
        try:
            __import__(package)
        except ImportError:
            missing.append(package)

    if missing:
        print("❌ 缺少以下依赖包:")
        for pkg in missing:
            print(f"   - {pkg}")
        print("\n请运行以下命令安装:")
        print("   pip install -r requirements_web.txt")
        return False

    return True

def check_env():
    """检查环境变量配置"""
    from dotenv import load_dotenv
    load_dotenv(override=True)

    required_vars = ['ANTHROPIC_API_KEY', 'MODEL_ID']
    missing = []

    for var in required_vars:
        if not os.getenv(var):
            missing.append(var)

    if missing:
        print("⚠️  警告: 以下环境变量未设置:")
        for var in missing:
            print(f"   - {var}")
        print("\n请在 .env 文件中配置这些变量")
        print("示例:")
        print("   ANTHROPIC_API_KEY=sk-your-key")
        print("   MODEL_ID=deepseek-chat")
        return False

    return True

def main():
    print("=" * 80)
    print("🚀 Agent Teams Web UI - 启动检查")
    print("=" * 80)

    # 检查依赖
    print("\n📦 检查依赖包...")
    if not check_dependencies():
        sys.exit(1)
    print("✅ 依赖包检查通过")

    # 检查环境变量
    print("\n🔧 检查环境配置...")
    if not check_env():
        response = input("\n是否继续启动? (y/n): ")
        if response.lower() != 'y':
            sys.exit(1)
    else:
        print("✅ 环境配置检查通过")

    # 启动 Web UI
    print("\n" + "=" * 80)
    print("🌐 启动 Web UI...")
    print("=" * 80)

    try:
        from web_ui import socketio, app, initialize_app
        initialize_app()
        socketio.run(app, host='0.0.0.0', port=5000, debug=True, allow_unsafe_werkzeug=True)
    except KeyboardInterrupt:
        print("\n\n👋 Web UI 已停止")
    except Exception as e:
        print(f"\n❌ 启动失败: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)

if __name__ == '__main__':
    main()
