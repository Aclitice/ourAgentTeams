"""Visible workspace scope and non-destructive draft versioning."""
from src import config
from src.cli.display import console
from src.models.gateway import project_scope
from src.leader.delivery import next_draft


def show_context(cfg):
    import os
    console.print(f"项目：{project_scope()}\n配置：{cfg._config_path}\n数据：{config.DATA_DIR}\n"
                  f"Leader：{cfg.leader.model} · 每次调用超时：{cfg.monitor.timeout_threshold_s}s\n"
                  f"工作区：{os.environ.get('OURAGENTTEAMS_WORKSPACE') or '未授权'} · "
                  f"草稿：{os.environ.get('OURAGENTTEAMS_DRAFT') or '未指定'}", markup=False)


def prepare_draft(workspace, draft):
    if not workspace:
        raise ValueError("请先指定工作区：--workspace PATH 或 /workspace PATH")
    selected = next_draft(workspace, draft)
    if selected != draft:
        console.print(f"保留原文件 {draft}，本次交付新版本 {selected}。", markup=False)
    return selected
