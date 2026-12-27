/** Apps Script backend for Tasks!A:J. Store SHEET_ID and ORCA_SHEET_TOKEN in Script Properties. */
const TASKS_SHEET = 'Tasks';
const HEADER = ['Id', 'Task', 'Status', 'Category', 'Reply', 'Result', 'CreatedAt', 'Parent', 'Thread', 'ReplyTo'];

function doPost(e) {
  try {
    const body = JSON.parse(e.postData.contents || '{}');
    const props = PropertiesService.getScriptProperties();
    if (!body.token || body.token !== props.getProperty('ORCA_SHEET_TOKEN')) {
      return json_({ok: false, error: 'unauthorized'});
    }
    const sheetId = props.getProperty('SHEET_ID');
    if (!sheetId) return json_({ok: false, error: 'SHEET_ID is not configured'});
    const sheet = SpreadsheetApp.openById(sheetId).getSheetByName(body.sheet || TASKS_SHEET);
    if (!sheet) return json_({ok: false, error: 'sheet not found'});

    if (body.action === 'list') {
      return json_({ok: true, values: sheet.getRange(body.range || 'A1:J500').getDisplayValues()});
    }
    if (body.action === 'claim') return claim_(sheet, body);
    if (body.action === 'stale') return stale_(sheet, body);
    if (body.action === 'finish') return finish_(sheet, body);
    if (body.action === 'append') return append_(sheet, body);
    return json_({ok: false, error: 'unknown action'});
  } catch (error) {
    return json_({ok: false, error: String(error)});
  }
}

function claim_(sheet, body) {
  const running = String(body.running || '');
  if (!/^running:[a-z]+@[^:]*:.+$/.test(running)) return json_({ok: false, error: 'bad running status'});
  const lock = LockService.getScriptLock();
  if (!lock.tryLock(10000)) return json_({ok: false, error: 'claim lock timeout'});
  try {
    const row = findIdRow_(sheet, String(body.id || ''));
    if (!row) return json_({ok: true, claimed: false});
    const current = String(sheet.getRange(row, 3).getDisplayValue()).toLowerCase();
    const expected = (body.expect || []).map(value => String(value).toLowerCase());
    if (expected.indexOf(current) < 0) return json_({ok: true, claimed: false, status: current});
    sheet.getRange(row, 3).setValue(running);
    SpreadsheetApp.flush();
    return json_({ok: true, claimed: true});
  } finally {
    lock.releaseLock();
  }
}

// Mark only: compare-and-set so a row that just finished is not overwritten.
function stale_(sheet, body) {
  const status = String(body.status || '');
  if (status.indexOf('stale:') !== 0) return json_({ok: false, error: 'bad stale status'});
  const lock = LockService.getScriptLock();
  if (!lock.tryLock(10000)) return json_({ok: false, error: 'stale lock timeout'});
  try {
    const row = findIdRow_(sheet, String(body.id || ''));
    if (!row) return json_({ok: true, marked: false});
    const current = String(sheet.getRange(row, 3).getDisplayValue()).toLowerCase();
    const expected = (body.expect || []).map(value => String(value).toLowerCase());
    if (expected.indexOf(current) < 0) return json_({ok: true, marked: false, status: current});
    sheet.getRange(row, 3).setValue(status);
    SpreadsheetApp.flush();
    return json_({ok: true, marked: true});
  } finally {
    lock.releaseLock();
  }
}

function finish_(sheet, body) {
  const lock = LockService.getScriptLock();
  if (!lock.tryLock(10000)) return json_({ok: false, error: 'finish lock timeout'});
  try {
    const row = findIdRow_(sheet, String(body.id || ''));
    if (!row) return json_({ok: false, error: 'id not found'});
    // E:F first; C last. A/B/D/G and H:J are never changed here.
    sheet.getRange(row, 5, 1, 2).setValues([[String(body.reply || ''), String(body.result || '')]]);
    sheet.getRange(row, 3).setValue(String(body.status || 'failed'));
    SpreadsheetApp.flush();
    return json_({ok: true});
  } finally {
    lock.releaseLock();
  }
}

function append_(sheet, body) {
  const values = (body.values || []).slice(0, HEADER.length).map(value => String(value || ''));
  while (values.length < HEADER.length) values.push('');
  const lock = LockService.getScriptLock();
  if (!lock.tryLock(10000)) return json_({ok: false, error: 'append lock timeout'});
  try {
    if (!values[0]) values[0] = Utilities.getUuid();
    sheet.appendRow(values);
    return json_({ok: true, id: values[0]});
  } finally {
    lock.releaseLock();
  }
}

function findIdRow_(sheet, id) {
  if (!id) return 0;
  const last = sheet.getLastRow();
  if (last < 2) return 0;
  const match = sheet.getRange(2, 1, last - 1, 1).createTextFinder(id).matchEntireCell(true).findNext();
  return match ? match.getRow() : 0;
}

function json_(value) {
  return ContentService.createTextOutput(JSON.stringify(value)).setMimeType(ContentService.MimeType.JSON);
}
