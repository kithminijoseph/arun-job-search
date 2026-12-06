/**
 * Adds a job to Arun's Job Tracker when he taps "✅ Applied: add to tracker" on a job alert.
 *
 * Setup (once): in the tracker, Extensions → Apps Script, paste this file, then
 *   Project Settings → Script properties → add TRACKER_KEY (the same value as the
 *   TRACKER_KEY secret in the GitHub repo), then Deploy → New deployment → Web app,
 *   Execute as: Me, Who has access: Anyone. Copy the web app URL into the
 *   TRACKER_URL secret in GitHub.
 *
 * Columns are found by their header text, so they can be moved or renamed freely
 * as long as the names below still match (case and spaces are ignored).
 */
const SHEET_NAME = 'Job Applications Copy';
const STATUS_ON_APPLY = 'Waiting';

const COLUMNS = {             // tracker header  ->  field sent by the job monitor
  'date opening': 'posted',
  'date applied': '_today',
  'company': 'company',
  'status': '_status',
  'position': 'title',
  'location': 'location',
  'sector': 'sector',
  'fit': 'fit',
  'why it fits': 'why',
  'already on cv': 'have',
  'could add to cv': 'add',
  'years asked': 'years',
  'salary': 'salary',
  'job link': 'url',
};

function doPost(e) {
  let job;
  try {
    job = JSON.parse(e.postData.contents);
  } catch (err) {
    return reply('Bad request');
  }
  const key = PropertiesService.getScriptProperties().getProperty('TRACKER_KEY');
  if (!key || job.key !== key) return reply('Not allowed');

  const lock = LockService.getScriptLock();
  lock.waitLock(20000);            // two quick taps shouldn't add two rows
  try {
    const sheet = SpreadsheetApp.getActive().getSheetByName(SHEET_NAME);
    const width = sheet.getLastColumn();
    const headers = sheet.getRange(1, 1, 1, width).getValues()[0].map(h => String(h).trim().toLowerCase());
    const col = name => headers.indexOf(name);

    // Skip if this job is already in the tracker (same link, or same company and position).
    const last = sheet.getLastRow();
    if (last > 1) {
      const rows = sheet.getRange(2, 1, last - 1, width).getValues();
      const norm = s => String(s || '').trim().toLowerCase();
      const dup = rows.some(r =>
        (col('job link') >= 0 && norm(r[col('job link')]) === norm(job.url)) ||
        (norm(r[col('company')]) === norm(job.company) && norm(r[col('position')]) === norm(job.title)));
      if (dup) return reply('Already in your tracker: ' + job.title);
    }

    const row = headers.map(h => {
      const field = COLUMNS[h];
      if (!field) return '';
      if (field === '_today') return new Date();
      if (field === '_status') return STATUS_ON_APPLY;
      if (field === 'posted' && job.posted) return new Date(job.posted + 'T00:00:00');
      if (field === 'url' && job.url) return job.url;
      return job[field] || '';
    });
    sheet.appendRow(row);
    return reply('Added to tracker: ' + job.company + ' – ' + job.title);
  } finally {
    lock.releaseLock();
  }
}

// Opening the web app URL in a browser shows this, which confirms the deployment works.
function doGet() {
  return reply('Job tracker endpoint is running.');
}

function reply(text) {
  return ContentService.createTextOutput(text).setMimeType(ContentService.MimeType.TEXT);
}
