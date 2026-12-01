"""Fast reads of the Salt master's job cache for the Lab Salt Console.

Through salt-api, every jobs.list_job or jobs.list_jobs call starts a runner: about 0.7 seconds each on a small master,
one at a time (salt-api fails on parallel runner calls), and each call adds a runner job to the job cache itself.
Activity reads 15 job results, so a page took 10 seconds or more.

The console service keeps one loader of the runner function jobs.list_jobs and calls it directly: no runner job, no
event, no salt-api queue. The job list is kept until a new job is published (the event loop calls invalidate()) and at
most LIST_TTL seconds. A single job is read the way jobs.list_job reads it (the master job cache returner's get_load and
get_jid), but with one MasterMinion kept for the life of the service instead of a new one per call. Results are the
same data salt-api returns.
"""
import logging
import re
import threading
import time

import salt.loader
import salt.minion
import salt.runners.jobs

log = logging.getLogger('salt-console.jobcache')
LIST_TTL = 30
JID = re.compile(r'^\d{20}$')


class JobCache:
    def __init__(self, opts):
        self.opts = opts
        self.lock = threading.Lock()
        self.fns = None
        self.mm = None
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

    def _returners(self):
        if self.mm is None:
            with self.lock:
                if self.mm is None:
                    self.mm = salt.minion.MasterMinion(self.opts, states=False, rend=False, matcher=False)
        return self.mm.returners

    def list_job(self, jid):
        if not JID.match(jid or ''):
            raise ValueError('not a job id: %s' % jid)
        rets = self._returners()
        name = self.opts.get('master_job_cache') or 'local_cache'
        ret = {'jid': jid}
        ret.update(salt.runners.jobs._format_jid_instance(jid, rets['%s.get_load' % name](jid) or {}))
        ret['Result'] = rets['%s.get_jid' % name](jid) or {}
        return ret
