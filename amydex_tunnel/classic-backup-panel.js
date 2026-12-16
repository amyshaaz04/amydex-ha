const element = id => document.getElementById(id);
const phases = {
  checking: 'Checking AmyDex',
  creating: 'Creating the Home Assistant backup',
  reading: 'Preparing the archive',
  uploading: 'Uploading to AmyDex',
  verifying: 'Verifying and saving the latest copy',
};
const readableBytes = bytes => new Intl.NumberFormat(undefined, { maximumFractionDigits: 1 })
  .format(bytes >= 1024 ** 3 ? bytes / 1024 ** 3 : bytes / 1024 ** 2) + (bytes >= 1024 ** 3 ? ' GiB' : ' MiB');
const dateTime = new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short' });

function render(status) {
  element('setup-card').hidden = !status.setup;
  element('setup-message').textContent = status.setup?.message ?? '';
  const job = status.progress;
  element('stage').textContent = job ? phases[job.phase] : status.error ? 'Last run failed' : 'Ready';
  element('progress-row').hidden = !job;
  const bar = element('progress');
  if (job?.total > 0) {
    bar.max = job.total;
    bar.value = job.bytes || 0;
  } else {
    bar.removeAttribute('value');
  }
  const details = [];
  if (job?.total > 0) {
    details.push(Math.floor((job.bytes || 0) / job.total * 100) + '%');
    details.push(readableBytes(job.bytes || 0) + ' of ' + readableBytes(job.total));
  } else if (job?.bytes > 0) {
    details.push(readableBytes(job.bytes) + ' prepared');
  }
  if (job && status.startedAt) {
    const elapsed = Math.max(0, Math.floor((Date.now() - Date.parse(status.startedAt)) / 1000));
    details.push(Math.floor(elapsed / 60) + ':' + String(elapsed % 60).padStart(2, '0') + ' elapsed');
  }
  element('transfer').textContent = details.join(' · ');
  element('error').hidden = !status.error || Boolean(job);
  element('error').textContent = status.error ?? '';
  element('run').disabled = !status.configured || Boolean(job);
  element('download').disabled = !status.configured || status.available === false;
  element('last-copy').textContent = status.updatedAt
    ? dateTime.format(new Date(status.updatedAt)) + (status.bytes ? ' · ' + readableBytes(status.bytes) : '')
    : status.checkingLatest ? 'Checking for a saved backup…'
      : status.available === false ? 'No backup saved yet.'
      : 'Backup status unavailable.';
  element('schedule').disabled = !status.configured;
  element('schedule').value = status.schedule ? 'pause' : 'enable';
  element('schedule').textContent = status.schedule ? 'Pause daily backups' : 'Enable daily backups';
  element('schedule-note').textContent = !status.configured
    ? status.setup ? 'Available after Classic setup completes.' : 'Enter your Classic site setup code in AmyDex Configuration to enable backups.'
    : status.schedule ? 'On · Runs once a day' : 'Paused · Manual backups are available';
}

async function refresh() {
  let interval = 10000;
  try {
    const response = await fetch('./status', { cache: 'no-store', signal: AbortSignal.timeout(8000) });
    if (!response.ok) throw new Error('Status unavailable');
    const status = await response.json();
    render(status);
    element('poll-note').hidden = true;
    if (status.progress) interval = 1800;
  } catch {
    element('poll-note').hidden = false;
  } finally {
    setTimeout(refresh, interval);
  }
}
void refresh();

{
  const account = document.querySelector('#migration-account');
  const home = document.querySelector('#migration-home');
  const status = document.querySelector('#migration-status');
  if (account && home && status) {
    const csrf = document.querySelector('input[name="csrf"]').value;
    let key;
    const api = async body => {
      const response = await fetch('./migration', {
        method: body ? 'POST' : 'GET',
        headers: { 'X-AmyDex-CSRF': csrf, ...(body ? { 'Content-Type': 'application/json' } : {}) },
        ...(body ? { body: JSON.stringify(body) } : {}),
      });
      const data = await response.json();
      if (!response.ok) throw new Error(data.error);
      return data;
    };
    const renderStatus = async () => {
      const data = await api();
      status.textContent = data.error || data.progress || '';
      if (data.complete) {
        account.hidden = true;
        home.hidden = true;
      }
    };
    if (!window.isSecureContext) {
      account.hidden = true;
      status.textContent = 'Open the controller over HTTPS to enter your previous account password.';
    } else {
      account.addEventListener('submit', async event => {
        event.preventDefault();
        const fields = new FormData(account);
        const password = fields.get('password');
        account.elements.password.value = '';
        const button = account.querySelector('button');
        button.disabled = true;
        status.textContent = 'Signing in to the previous account…';
        try {
          const data = await api({ action: 'discover', email: fields.get('email'), password });
          key = data.key;
          home.elements.home.replaceChildren(...data.homes.map(item => new Option(item.name, item.id)));
          home.hidden = false;
          account.hidden = true;
          status.textContent = 'Select the previous home to copy to this controller.';
        } catch (error) {
          status.textContent = error.message;
        } finally {
          button.disabled = false;
        }
      });
      home.addEventListener('submit', async event => {
        event.preventDefault();
        home.hidden = true;
        const timer = setInterval(() => void renderStatus().catch(() => {}), 1800);
        try {
          status.textContent = 'Starting the migration…';
          await api({ action: 'migrate', key, home: home.elements.home.value });
          await renderStatus();
          const queued = setInterval(async () => {
            try {
              const data = await api();
              status.textContent = data.error || data.progress || '';
              if (!data.busy) {
                clearInterval(queued);
                if (data.error) account.hidden = false;
              }
            } catch {}
          }, 2200);
        } catch (error) {
          status.textContent = error.message;
          account.hidden = false;
        } finally {
          clearInterval(timer);
          key = undefined;
        }
      });
      void renderStatus().catch(() => {});
    }
  }
}
