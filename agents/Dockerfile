FROM node:20-slim

WORKDIR /app

# Copy package files + vendored dependency
COPY agents/package.json agents/open-multi-agent.tgz ./

# Install all dependencies (need typescript for build step)
RUN npm install

# Copy and build TypeScript source
COPY agents/tsconfig.json ./
COPY agents/src/ ./src/

# Create skills directories (for learned portal patterns)
RUN mkdir -p skills/canvas skills/schoology skills/blackboard skills/university

RUN npm run build

EXPOSE 3100

CMD ["node", "dist/index.js"]
