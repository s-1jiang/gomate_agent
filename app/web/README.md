# 前端入口

前端源码位于 [frontend/](../../frontend/README.md)，此目录不提供独立页面。

本地开发通过 Vite 将 `/api` 和 `/health` 转发给 FastAPI；Docker 中由 Nginx 完成同源转发。
生产静态文件独立封装在前端镜像中，FastAPI 保留 API 与 `/docs` 调试页面。

页面支持聊天、知识库、地点地图和行程时间轴。开发与构建见前端 README，部署见 [Docker 文档](../../docs/DOCKER.md)。
