"""业务路由汇总：所有模块共用一套资源路由，流水线路由独立注册。

流水线路由必须先于资源路由注册：/api/pipeline 下有两段式静态路径
（如 /api/pipeline/resume-screening），若资源路由的 /api/{module}/{entry_id}
先注册，会把它们当成 entry_id 抢先匹配而返回 422。
"""
from __future__ import annotations

from app.routers import resource, pipeline_routes

ROUTERS = [pipeline_routes, resource]