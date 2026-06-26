FROM node:20-alpine

WORKDIR /app

COPY package.json ./
RUN npm install

COPY . .

EXPOSE 5173

# Vite dev server (HMR) — simplest path for a local `docker-compose up` demo.
CMD ["npm", "run", "dev", "--", "--host", "0.0.0.0"]
