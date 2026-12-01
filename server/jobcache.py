"""Fast reads of the Salt master's job cache for the Lab Salt Console.

Through salt-api, every jobs.list_job or jobs.list_jobs call starts a runner: about 0.7 seconds each on a small master,
one at a time (salt-api fails on parallel runner calls), and each call adds a runner job to the job cache itself.
Activity reads 15 job results, so a page took 10 seconds or more.

The console service keeps one loader of the same runner functions (jobs.list_jobs and jobs.list_job) and calls them
directly: no runner job, no event, no salt-api queue. The job list is kept until a new job is published (the event loop
calls invalidate()) and at most LIST_TTL seconds. Results are the same data salt-api returns.
"""
import logging
import re
import threading
import time

import salt.loader

log = logging.getLogger('salt-console.jobcache')
LIST_TTL = 30
JID = re.compile(r'^\d{20}$')


class JobCache:
    def __init__(self, opts):
        self.opts = opts
        self.lock = threading.Lock()
        self.fns = None
        self.jobs = None
        self.jobs_ts = 0.0
        self.gen = 0

    def _fns(self):
        if self.fns is None:
            utils = salt.loader.utils(self.opts)
            self.fns = salt.loader.runner(self.opts, utils=utils)
        return self.fns

    def invalidate(self):
        self.gen += 1

    def list_jobs(self):
        gen = self.gen
        if self.jobs is not None and self.jobs[0] == gen and time.time() - self.jobs_ts < LIST_TTL:
            return self.jobs[1]
        with self.lock:
            if self.jobs is not None and self.jobs[0] == gen and time.time() - self.jobs_ts < LIST_TTL:
                return self.jobs[1]
            data = self._fns()['jobs.list_jobs']()
            self.jobs, self.jobs_ts = (gen, data), time.time()
            return data

    def list_job(self, jid):
        if not JID.match(jid or ''):
            raise ValueError('not a job id: %s' % jid)
        with self.lock:
            return self._fns()['jobs.list_job'](jid)
