# 第一阶段：TypeScript 类型检查 + Vite 生产静态打包
FROM node:22-alpine AS builder

ARG NPM_REGISTRY=""

WORKDIR /app
COPY package.json tsconfig.json vite.config.ts index.html ./
RUN if [ -n "$NPM_REGISTRY" ]; then \
      npm install --no-audit --no-fund --registry="$NPM_REGISTRY"; \
    else \
      npm install --no-audit --no-fund; \
    fi
COPY src ./src
RUN npm run build

# 第二阶段：轻量 Nginx 静态托管并反向代理 /api/ 与 SSE 流
FROM nginx:1.27-alpine

COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=builder /app/dist /usr/share/nginx/html

EXPOSE 80
CMD ["nginx", "-g", "daemon off;"]
