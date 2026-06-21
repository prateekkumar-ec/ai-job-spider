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

// Where PM2 writes stdout/stderr. By default PM2 dumps logs under ~/.pm2/logs, which sits on the
// ROOT disk and can fill it up. Point this at the big data disk instead. Override with
// JOB_SCRAPER_LOG_DIR; the dir must already exist (PM2 won't mkdir):  mkdir -p /mnt/disk/pm2/logs/job_scraper
const path = require("path");
const LOG_DIR = process.env.JOB_SCRAPER_LOG_DIR || "/mnt/disk/pm2/job_scraper_logs";
const logs = (name) => ({
  out_file: path.join(LOG_DIR, `${name}.out.log`),
  error_file: path.join(LOG_DIR, `${name}.err.log`),
  pid_file: path.join(LOG_DIR, `${name}.pid`),
});

// `.env` is loaded by the app itself (python-dotenv) as long as cwd is the project dir — which it
// is (__dirname). So MONGO_URI / OPENAI_API_KEY / EXEC_WORKERS etc. come from .env, not from here.
const common = {
  cwd: __dirname,
  interpreter: "none",   // run BIN directly; do NOT wrap it in node
  // PM2 captures stdout through a PIPE (not a TTY), so Python block-buffers and logs arrive in
  // big chunks. Force unbuffered so lines stream live. Must be a real env var (set before the
  // interpreter starts) — .env/dotenv loads too late to change buffering.
  env: { PYTHONUNBUFFERED: "1" },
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
      ...logs("scraper-api"),
      name: "JobScraper_Server",
      script: BIN,
      args: "serve --host 127.0.0.1 --port 8000",
    },
    {
      // Onboarding queue drainer — claims one queued site at a time, runs explore+generate+verify.
      // Heavy: this box needs Playwright + a browser + Docker. Single instance (one at a time).
      ...common,
      ...logs("scraper-onboard"),
      name: "JobScraper_Onboard_Worker",
      script: BIN,
      args: "onboard-worker",   // empty-poll interval comes from ONBOARD_INTERVAL in .env
    },
    {
      // Scraping loop — runs each active scraper ONCE PER DAY (checks hourly for due ones; bounded
      // by --workers / EXEC_WORKERS). Also needs Docker. Remove this app if you run exec elsewhere.
      ...common,
      ...logs("scraper-exec"),
      name: "JobScraper_Exec_Worker",
      script: BIN,
      args: "exec",   // due-check interval comes from EXEC_INTERVAL in .env
    },
  ],
};
