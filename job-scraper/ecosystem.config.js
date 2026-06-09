// PM2 process definitions for the job-scraper long-running services.
//
//   pm2 start ecosystem.config.js          # start all
//   pm2 start ecosystem.config.js --only scraper-api
//   pm2 logs scraper-onboard               # tail one
//   pm2 restart ecosystem.config.js        # after a deploy
//   pm2 save && pm2 startup                # persist across reboots
//
// IMPORTANT: set BIN to the `job-scraper` console script INSIDE your venv. PM2's daemon does not
// inherit your activated venv, so a bare "job-scraper" on PATH usually won't resolve. Find it with
// (venv activated):  `which job-scraper`  — e.g. /home/ubuntu/.../bin/job-scraper
const BIN = process.env.JOB_SCRAPER_BIN || "job-scraper";

// `.env` is loaded by the app itself (python-dotenv) as long as cwd is the project dir — which it
// is (__dirname). So MONGO_URI / OPENAI_API_KEY / EXEC_WORKERS etc. come from .env, not from here.
const common = {
  cwd: __dirname,
  interpreter: "none",   // run BIN directly; do NOT wrap it in node
  autorestart: true,
  max_restarts: 10,
  restart_delay: 5000,   // wait 5s between restarts so a crash-loop doesn't hammer the box
  kill_timeout: 10000,   // give a process 10s to exit on restart; a mid-onboard kill is SAFE —
  //                        the worker requeues orphaned 'running' jobs on its next startup
  time: true,            // timestamp every log line
  merge_logs: true,
};

module.exports = {
  apps: [
    {
      // Stateless HTTP API — only queues sites into Mongo. Light; can scale instances if needed.
      ...common,
      name: "scraper-api",
      script: BIN,
      args: "serve --host 0.0.0.0 --port 8000",
    },
    {
      // Onboarding queue drainer — claims one queued site at a time, runs explore+generate+verify.
      // Heavy: this box needs Playwright + a browser + Docker. Single instance (one at a time).
      ...common,
      name: "scraper-onboard",
      script: BIN,
      args: "onboard-worker --interval 30",
    },
    {
      // Scraping loop — runs each active scraper ONCE PER DAY (checks hourly for due ones; bounded
      // by --workers / EXEC_WORKERS). Also needs Docker. Remove this app if you run exec elsewhere.
      ...common,
      name: "scraper-exec",
      script: BIN,
      args: "exec --interval 3600",
    },
  ],
};
