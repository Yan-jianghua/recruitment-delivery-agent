FROM node:22-alpine

WORKDIR /app
COPY package.json tsconfig.json vite.config.ts index.html ./
RUN npm install --no-audit --no-fund
COPY src ./src

EXPOSE 5173
CMD ["npm", "run", "dev"]
