'use strict';

const vscode = require('vscode');
const { spawn } = require('child_process');
const path = require('path');

class LspClient {
  constructor(pythonPath, extensionPath, diagnostics, outputChannel) {
    this.pythonPath = pythonPath;
    this.extensionPath = extensionPath;
    this.diagnostics = diagnostics;
    this.outputChannel = outputChannel;
    this.proc = null;
    this.nextId = 1;
    this.pending = new Map();
    this.buffer = Buffer.alloc(0);
    this.ready = false;
  }

  start(workspaceFolders, settings) {
    if (this.proc) {
      return Promise.resolve();
    }

    const candidates = [{ cmd: this.pythonPath, args: ['-u', '-m', 'server.lsp_server'] }];
    if (this.pythonPath === 'python3') {
      candidates.push({ cmd: 'python', args: ['-u', '-m', 'server.lsp_server'] });
      if (process.platform === 'win32') {
        candidates.push({ cmd: 'py', args: ['-3', '-u', '-m', 'server.lsp_server'] });
      }
    }

    const tryCandidate = (idx) => {
      const { cmd, args } = candidates[idx];
      return this._spawnAndInit(cmd, args, workspaceFolders, settings).catch((err) => {
        if (err && err.code === 'ENOENT' && idx + 1 < candidates.length) {
          this.outputChannel.appendLine(`'${cmd}' not found, trying '${candidates[idx + 1].cmd}'...`);
          return tryCandidate(idx + 1);
        }
        throw err;
      });
    };

    return tryCandidate(0);
  }

  _spawnAndInit(cmd, args, workspaceFolders, settings) {
    this.buffer = Buffer.alloc(0);
    this.proc = spawn(cmd, args, {
      cwd: this.extensionPath,
      stdio: ['pipe', 'pipe', 'pipe'],
    });

    this.proc.stdout.on('data', (chunk) => this._onData(chunk));
    this.proc.stderr.on('data', (chunk) => {
      this.outputChannel.appendLine(chunk.toString('utf8').trimEnd());
    });
    this.proc.stdin.on('error', (err) => {
      this.outputChannel.appendLine(`SQF Language Server stdin error: ${err.message}`);
    });
    this.proc.on('error', (err) => {
      this.outputChannel.appendLine(`SQF Language Server failed to start (${cmd}): ${err.message}`);
      this.proc = null;
      this.ready = false;
      for (const { reject } of this.pending.values()) {
        reject(err);
      }
      this.pending.clear();
    });
    this.proc.on('exit', (code) => {
      this.outputChannel.appendLine(`SQF Language Server exited with code ${code}`);
      this.proc = null;
      this.ready = false;
      for (const { reject } of this.pending.values()) {
        reject(new Error('Language server exited'));
      }
      this.pending.clear();
    });

    const wf = (workspaceFolders || []).map((f) => ({
      uri: f.uri.toString(),
      name: f.name,
    }));

    return this.sendRequest('initialize', {
      processId: process.pid,
      rootUri: wf.length > 0 ? wf[0].uri : null,
      workspaceFolders: wf,
      initializationOptions: { settings },
      capabilities: {},
    }).then(() => {
      this.sendNotification('initialized', {});
      this.ready = true;
    });
  }

  stop() {
    if (!this.proc) return;
    try {
      this.sendRequest('shutdown', {}).catch(() => {});
      this.sendNotification('exit', {});
    } catch (_) {
      // ignore
    }
    this.proc.kill();
    this.proc = null;
    this.ready = false;
  }

  sendRequest(method, params) {
    if (!this.proc) {
      return Promise.reject(new Error('Language server not running'));
    }
    const id = this.nextId++;
    const payload = { jsonrpc: '2.0', id, method, params };
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      this._writeMessage(payload);
    });
  }

  sendNotification(method, params) {
    if (!this.proc) return;
    this._writeMessage({ jsonrpc: '2.0', method, params });
  }

  _writeMessage(payload) {
    if (!this.proc || !this.proc.stdin || this.proc.stdin.destroyed) return;
    const body = Buffer.from(JSON.stringify(payload), 'utf8');
    const header = Buffer.from(`Content-Length: ${body.length}\r\n\r\n`, 'ascii');
    this.proc.stdin.write(Buffer.concat([header, body]));
  }

  _onData(chunk) {
    this.buffer = Buffer.concat([this.buffer, chunk]);
    while (true) {
      const sepIdx = this.buffer.indexOf('\r\n\r\n');
      if (sepIdx === -1) break;
      const headerStr = this.buffer.slice(0, sepIdx).toString('ascii');
      const match = /Content-Length:\s*(\d+)/i.exec(headerStr);
      if (!match) {
        this.buffer = this.buffer.slice(sepIdx + 4);
        continue;
      }
      const len = parseInt(match[1], 10);
      const totalLen = sepIdx + 4 + len;
      if (this.buffer.length < totalLen) break;

      const bodyStr = this.buffer.slice(sepIdx + 4, totalLen).toString('utf8');
      this.buffer = this.buffer.slice(totalLen);

      let msg;
      try {
        msg = JSON.parse(bodyStr);
      } catch (err) {
        this.outputChannel.appendLine(`JSON parse error: ${err.message}`);
        continue;
      }
      this._handleMessage(msg);
    }
  }

  _handleMessage(msg) {
    if (Object.prototype.hasOwnProperty.call(msg, 'id') && this.pending.has(msg.id)) {
      const { resolve, reject } = this.pending.get(msg.id);
      this.pending.delete(msg.id);
      if (msg.error) {
        reject(new Error(msg.error.message || 'LSP error'));
      } else {
        resolve(msg.result);
      }
      return;
    }

    if (msg.method === 'textDocument/publishDiagnostics' && msg.params) {
      const uri = vscode.Uri.parse(msg.params.uri);
      const raw = msg.params.diagnostics || [];
      if (raw.length === 0) {
        this.diagnostics.delete(uri);
        return;
      }
      const diags = raw.map((d) => {
        const range = new vscode.Range(
          new vscode.Position(d.range.start.line, d.range.start.character),
          new vscode.Position(d.range.end.line, d.range.end.character)
        );
        const sevMap = {
          1: vscode.DiagnosticSeverity.Error,
          2: vscode.DiagnosticSeverity.Warning,
          3: vscode.DiagnosticSeverity.Information,
          4: vscode.DiagnosticSeverity.Hint,
        };
        const diag = new vscode.Diagnostic(
          range,
          d.message,
          sevMap[d.severity] ?? vscode.DiagnosticSeverity.Error
        );
        diag.code = d.code;
        diag.source = d.source || 'arma3-sqf-linter';
        return diag;
      });
      this.diagnostics.set(uri, diags);
    }
  }
}

const HEMTT_EXTENSION_ID = 'BrettMayson.hemtt';

function isHemttInstalled() {
  return Boolean(vscode.extensions.getExtension(HEMTT_EXTENSION_ID));
}

function resolveHemttCompatibility(mode) {
  if (mode === 'on') return true;
  if (mode === 'off') return false;
  return isHemttInstalled();
}

function getSettings() {
  const cfg = vscode.workspace.getConfiguration('sqfLinter');
  const hemttCompatibility = cfg.get('hemttCompatibility', 'auto');
  return {
    pythonPath: cfg.get('pythonPath', 'python3'),
    enabledMods: cfg.get('enabledMods', { cba: true, ace: true, acre: true, tfar: true, zen: true }),
    checkMissingPrivate: cfg.get('checkMissingPrivate', false),
    checkCommandCase: cfg.get('checkCommandCase', false),
    unknownGlobalSeverity: cfg.get('unknownGlobalSeverity', 'warning'),
    typeCheckSeverity: cfg.get('typeCheckSeverity', 'warning'),
    checkUnusedLocals: cfg.get('checkUnusedLocals', false),
    ignoredGlobals: cfg.get('ignoredGlobals', []),
    disabledRules: cfg.get('disabledRules', []),
    ignoredFiles: cfg.get('ignoredFiles', ['cba_settings.sqf']),
    hemttCompatibility,
    hemttCompatibilityActive: resolveHemttCompatibility(hemttCompatibility),
  };
}

function appendCodeToDirectiveLine(lineText, directiveKind, code) {
  const re = new RegExp(`^([ \\t]*//\\s*sqf-${directiveKind}\\b(?:\\s*:?\\s*))(.*)$`, 'i');
  const m = re.exec(lineText);
  if (!m) return null;
  const prefix = m[1];
  const tail = m[2];
  let codePart = tail;
  let reasonPart = '';
  const dashIdx = tail.indexOf('--');
  if (dashIdx !== -1) {
    codePart = tail.slice(0, dashIdx);
    reasonPart = ' ' + tail.slice(dashIdx).trimStart();
  }
  const existingCodes = [];
  const extraTokens = [];
  for (const tok of codePart.trim().split(/[\s,]+/)) {
    if (!tok) continue;
    if (extraTokens.length === 0 && /^[A-Za-z]{2,4}\d{3}$/.test(tok)) {
      existingCodes.push(tok.toUpperCase());
    } else {
      extraTokens.push(tok);
    }
  }
  if (existingCodes.length === 0) return null;
  const codeUp = code.toUpperCase();
  if (!existingCodes.includes(codeUp)) {
    existingCodes.push(codeUp);
  }
  const sep = /[ \t]$/.test(prefix) ? '' : ' ';
  const extraSuffix = extraTokens.length > 0 ? ' ' + extraTokens.join(' ') : '';
  return `${prefix}${sep}${existingCodes.join(', ')}${extraSuffix}${reasonPart}`;
}

async function applySuppressLineEdit(doc, targetLine, code) {
  const lineIdx = Math.max(0, Math.min(targetLine, doc.lineCount - 1));
  const wsEdit = new vscode.WorkspaceEdit();
  if (code && lineIdx > 0) {
    const prevText = doc.lineAt(lineIdx - 1).text;
    const updated = appendCodeToDirectiveLine(prevText, 'disable-next-line', code);
    if (updated !== null) {
      wsEdit.replace(
        doc.uri,
        new vscode.Range(lineIdx - 1, 0, lineIdx - 1, prevText.length),
        updated
      );
      await vscode.workspace.applyEdit(wsEdit);
      return;
    }
  }
  const lineText = doc.lineAt(lineIdx).text;
  const indentMatch = /^[ \t]*/.exec(lineText);
  const indent = indentMatch ? indentMatch[0] : '';
  const directive = code
    ? `${indent}// sqf-disable-next-line ${code.toUpperCase()}\n`
    : `${indent}// sqf-disable-next-line\n`;
  wsEdit.insert(doc.uri, new vscode.Position(lineIdx, 0), directive);
  await vscode.workspace.applyEdit(wsEdit);
}

async function applySuppressFileEdit(doc, code) {
  const wsEdit = new vscode.WorkspaceEdit();
  if (code) {
    const scanMax = Math.min(doc.lineCount, 10);
    for (let i = 0; i < scanMax; i++) {
      const row = doc.lineAt(i).text;
      const updated = appendCodeToDirectiveLine(row, 'disable-file', code);
      if (updated !== null) {
        wsEdit.replace(doc.uri, new vscode.Range(i, 0, i, row.length), updated);
        await vscode.workspace.applyEdit(wsEdit);
        return;
      }
    }
  }
  const directive = code ? `// sqf-disable-file ${code.toUpperCase()}\n` : '// sqf-disable-file\n';
  wsEdit.insert(doc.uri, new vscode.Position(0, 0), directive);
  await vscode.workspace.applyEdit(wsEdit);
}

async function addToListSetting(key, value, caseInsensitive = true) {
  const cfg = vscode.workspace.getConfiguration('sqfLinter');
  const target =
    vscode.workspace.workspaceFolders && vscode.workspace.workspaceFolders.length > 0
      ? vscode.ConfigurationTarget.Workspace
      : vscode.ConfigurationTarget.Global;
  const current = cfg.get(key, []);
  const list = Array.isArray(current) ? [...current] : [];
  const exists = list.some((item) =>
    caseInsensitive
      ? String(item).toLowerCase() === String(value).toLowerCase()
      : String(item) === String(value)
  );
  if (!exists) {
    list.push(value);
    await cfg.update(key, list, target);
  }
  return !exists;
}

function toLspCompletionKind(kind) {
  const map = {
    3: vscode.CompletionItemKind.Function,
    6: vscode.CompletionItemKind.Variable,
    14: vscode.CompletionItemKind.Keyword,
  };
  return map[kind] ?? vscode.CompletionItemKind.Text;
}

let client = null;

async function activate(context) {
  const outputChannel = vscode.window.createOutputChannel('Arma 3 SQF Linter');
  const diagnostics = vscode.languages.createDiagnosticCollection('arma3-sqf-linter');
  const settings = getSettings();

  client = new LspClient(settings.pythonPath, context.extensionPath, diagnostics, outputChannel);
  try {
    await client.start(vscode.workspace.workspaceFolders, settings);
  } catch (err) {
    vscode.window.showErrorMessage(`Failed to start SQF Language Server: ${err.message}`);
    return;
  }

  const sendOpen = (doc) => {
    if (doc.languageId !== 'sqf') return;
    client.sendNotification('textDocument/didOpen', {
      textDocument: {
        uri: doc.uri.toString(),
        languageId: doc.languageId,
        version: doc.version,
        text: doc.getText(),
      },
    });
  };

  for (const doc of vscode.workspace.textDocuments) {
    sendOpen(doc);
  }

  const changeTimers = new Map();

  const flushPendingChange = (doc) => {
    const key = doc.uri.toString();
    const pending = changeTimers.get(key);
    if (pending) {
      clearTimeout(pending.timer);
      changeTimers.delete(key);
      client.sendNotification('textDocument/didChange', {
        textDocument: { uri: key, version: doc.version },
        contentChanges: [{ text: doc.getText() }],
      });
    }
  };

  const flushAllPendingChanges = () => {
    for (const [key, pending] of Array.from(changeTimers.entries())) {
      clearTimeout(pending.timer);
      changeTimers.delete(key);
      client.sendNotification('textDocument/didChange', {
        textDocument: { uri: key, version: pending.doc.version },
        contentChanges: [{ text: pending.doc.getText() }],
      });
    }
  };

  const watcher = vscode.workspace.createFileSystemWatcher('**/*.{sqf,hpp,ext,cpp,yml}');
  const notifyWatched = (uri, type) => {
    client.sendNotification('workspace/didChangeWatchedFiles', {
      changes: [{ uri: uri.toString(), type }],
    });
  };
  watcher.onDidCreate((uri) => notifyWatched(uri, 1));
  watcher.onDidChange((uri) => notifyWatched(uri, 2));
  watcher.onDidDelete((uri) => notifyWatched(uri, 3));

  const legend = new vscode.SemanticTokensLegend(
    ['keyword', 'type', 'function', 'macro', 'variable', 'parameter'],
    []
  );

  let lastHemttCompatActive = settings.hemttCompatibilityActive;

  const logHemttCompatStatus = (curSettings) => {
    const installed = isHemttInstalled();
    const state = curSettings.hemttCompatibilityActive ? 'active' : 'inactive';
    outputChannel.appendLine(
      `HEMTT compatibility mode: ${state} (setting=${curSettings.hemttCompatibility}, ${HEMTT_EXTENSION_ID} ${installed ? 'detected' : 'not detected'})`
    );
  };

  logHemttCompatStatus(settings);

  context.subscriptions.push(
    diagnostics,
    outputChannel,
    watcher,
    vscode.workspace.onDidOpenTextDocument(sendOpen),
    vscode.workspace.onDidChangeTextDocument((e) => {
      const doc = e.document;
      if (doc.languageId !== 'sqf') return;
      const key = doc.uri.toString();
      const existing = changeTimers.get(key);
      if (existing) {
        clearTimeout(existing.timer);
      }
      const timer = setTimeout(() => {
        changeTimers.delete(key);
        client.sendNotification('textDocument/didChange', {
          textDocument: { uri: key, version: doc.version },
          contentChanges: [{ text: doc.getText() }],
        });
      }, 180);
      changeTimers.set(key, { timer, doc });
    }),
    vscode.workspace.onDidSaveTextDocument((doc) => {
      const fname = path.basename(doc.fileName).toLowerCase();
      if (doc.languageId === 'sqf') {
        const key = doc.uri.toString();
        const existing = changeTimers.get(key);
        if (existing) {
          clearTimeout(existing.timer);
          changeTimers.delete(key);
        }
      }
      if (doc.languageId === 'sqf' || fname === 'description.ext' || fname === 'config.cpp' || fname.endsWith('.hpp') || fname.endsWith('.ext') || fname.endsWith('.yml')) {
        client.sendNotification('textDocument/didSave', {
          textDocument: { uri: doc.uri.toString() },
          text: doc.getText(),
        });
      }
    }),
    vscode.workspace.onDidCloseTextDocument((doc) => {
      if (doc.languageId !== 'sqf') return;
      const key = doc.uri.toString();
      const existing = changeTimers.get(key);
      if (existing) {
        clearTimeout(existing.timer);
        changeTimers.delete(key);
      }
      client.sendNotification('textDocument/didClose', {
        textDocument: { uri: key },
      });
    }),
    vscode.workspace.onDidChangeConfiguration((e) => {
      if (e.affectsConfiguration('sqfLinter')) {
        const nextSettings = getSettings();
        if (nextSettings.hemttCompatibilityActive !== lastHemttCompatActive) {
          lastHemttCompatActive = nextSettings.hemttCompatibilityActive;
          logHemttCompatStatus(nextSettings);
        }
        client.sendNotification('workspace/didChangeConfiguration', {
          settings: nextSettings,
        });
      }
    }),
    vscode.extensions.onDidChange(() => {
      const nextSettings = getSettings();
      if (nextSettings.hemttCompatibilityActive !== lastHemttCompatActive) {
        lastHemttCompatActive = nextSettings.hemttCompatibilityActive;
        logHemttCompatStatus(nextSettings);
        client.sendNotification('workspace/didChangeConfiguration', {
          settings: nextSettings,
        });
      }
    }),
    vscode.commands.registerCommand('sqfLinter.reloadConfigs', async () => {
      await client.sendRequest('sqfLinter/reloadConfigs', {});
      vscode.window.showInformationMessage('SQF Linter: Reloaded workspace configs and custom functions.');
    }),
    vscode.commands.registerCommand('sqfLinter.fixCommandCase', async () => {
      const editor = vscode.window.activeTextEditor;
      if (!editor || editor.document.languageId !== 'sqf') {
        vscode.window.showInformationMessage('SQF Linter: Open an SQF file to fix command casing.');
        return;
      }
      const doc = editor.document;
      flushPendingChange(doc);
      const res = await client.sendRequest('sqfLinter/fixCommandCase', {
        textDocument: { uri: doc.uri.toString() },
      });
      const edits = (res && Array.isArray(res.edits)) ? res.edits : [];
      if (edits.length === 0) {
        vscode.window.showInformationMessage('SQF Linter: Command casing is already up to date.');
        return;
      }
      const wsEdit = new vscode.WorkspaceEdit();
      for (const ed of edits) {
        const range = new vscode.Range(
          ed.range.start.line,
          ed.range.start.character,
          ed.range.end.line,
          ed.range.end.character
        );
        wsEdit.replace(doc.uri, range, ed.newText);
      }
      await vscode.workspace.applyEdit(wsEdit);
      vscode.window.showInformationMessage(`SQF Linter: Fixed casing for ${edits.length} command(s).`);
    }),
    vscode.commands.registerCommand('sqfLinter.addIgnoredGlobal', async (globalName) => {
      if (!globalName || typeof globalName !== 'string') return;
      const added = await addToListSetting('ignoredGlobals', globalName, true);
      if (added) {
        vscode.window.showInformationMessage(`SQF Linter: Added '${globalName}' to sqfLinter.ignoredGlobals.`);
      } else {
        vscode.window.showInformationMessage(`SQF Linter: '${globalName}' is already in sqfLinter.ignoredGlobals.`);
      }
    }),
    vscode.commands.registerCommand('sqfLinter.disableRule', async (ruleCode) => {
      if (!ruleCode || typeof ruleCode !== 'string') return;
      const codeUp = ruleCode.toUpperCase();
      const added = await addToListSetting('disabledRules', codeUp, true);
      if (added) {
        vscode.window.showInformationMessage(`SQF Linter: Disabled rule ${codeUp} in sqfLinter.disabledRules.`);
      } else {
        vscode.window.showInformationMessage(`SQF Linter: Rule ${codeUp} is already in sqfLinter.disabledRules.`);
      }
    }),
    vscode.commands.registerCommand('sqfLinter.suppressDiagnostic', async () => {
      const editor = vscode.window.activeTextEditor;
      if (!editor || editor.document.languageId !== 'sqf') {
        vscode.window.showInformationMessage('SQF Linter: Open an SQF file to suppress a warning or error.');
        return;
      }
      const doc = editor.document;
      flushPendingChange(doc);
      const fileDiags = diagnostics.get(doc.uri) || [];
      if (fileDiags.length === 0) {
        vscode.window.showInformationMessage('SQF Linter: No warnings or errors to suppress in this file.');
        return;
      }

      const sel = editor.selection;
      const cursorLine = sel.active.line;
      let matching = fileDiags.filter((d) => d.range.intersection(sel) !== undefined || d.range.contains(sel.active));
      if (matching.length === 0) {
        matching = fileDiags.filter((d) => d.range.start.line <= cursorLine && d.range.end.line >= cursorLine);
      }
      const usedFileFallback = matching.length === 0;
      if (usedFileFallback) {
        matching = Array.from(fileDiags);
      }

      let chosenDiag = matching[0];
      if (matching.length > 1 || usedFileFallback) {
        const diagItems = matching.map((d) => {
          const code = String(d.code || '').toUpperCase();
          const sev = d.severity === vscode.DiagnosticSeverity.Error ? 'Error'
            : d.severity === vscode.DiagnosticSeverity.Warning ? 'Warning'
            : d.severity === vscode.DiagnosticSeverity.Information ? 'Info' : 'Hint';
          return {
            label: `[${code}] Line ${d.range.start.line + 1} (${sev})`,
            description: d.message,
            diag: d,
          };
        });
        if (!usedFileFallback) {
          diagItems.push({
            label: `Suppress all diagnostics on line ${cursorLine + 1}`,
            description: '// sqf-disable-next-line',
            diag: null,
            suppressAllLine: cursorLine,
          });
        }
        const picked = await vscode.window.showQuickPick(diagItems, {
          placeHolder: usedFileFallback
            ? 'No diagnostic on current line — pick a warning/error in this file to suppress'
            : `Select the warning/error on line ${cursorLine + 1} to suppress`,
        });
        if (!picked) return;
        if (picked.diag === null) {
          await applySuppressLineEdit(doc, picked.suppressAllLine, null);
          return;
        }
        chosenDiag = picked.diag;
      }

      const code = String(chosenDiag.code || '').toUpperCase();
      const targetLine = chosenDiag.range.start.line;
      const actionItems = [
        {
          label: `Suppress ${code} on line ${targetLine + 1}`,
          description: `Insert // sqf-disable-next-line ${code}`,
          action: 'line',
        },
        {
          label: `Suppress ${code} in this file`,
          description: `Insert // sqf-disable-file ${code}`,
          action: 'file',
        },
      ];

      let unknownGlobalName = null;
      if (code === 'LNT004') {
        const gm = /Unknown global identifier or function '([^']+)'/.exec(chosenDiag.message || '');
        if (gm) {
          unknownGlobalName = gm[1];
          actionItems.splice(1, 0, {
            label: `Ignore global '${unknownGlobalName}' in workspace settings`,
            description: 'Add to sqfLinter.ignoredGlobals',
            action: 'global',
          });
        }
      }

      actionItems.push(
        {
          label: `Disable rule ${code} in workspace settings`,
          description: 'Add to sqfLinter.disabledRules',
          action: 'rule',
        },
        {
          label: `Suppress all warnings/errors on line ${targetLine + 1}`,
          description: 'Insert // sqf-disable-next-line',
          action: 'lineAll',
        }
      );

      const pickedAction = await vscode.window.showQuickPick(actionItems, {
        placeHolder: `[${code}] ${chosenDiag.message}`,
      });
      if (!pickedAction) return;

      if (pickedAction.action === 'line') {
        await applySuppressLineEdit(doc, targetLine, code);
      } else if (pickedAction.action === 'lineAll') {
        await applySuppressLineEdit(doc, targetLine, null);
      } else if (pickedAction.action === 'file') {
        await applySuppressFileEdit(doc, code);
      } else if (pickedAction.action === 'global' && unknownGlobalName) {
        await vscode.commands.executeCommand('sqfLinter.addIgnoredGlobal', unknownGlobalName);
      } else if (pickedAction.action === 'rule') {
        await vscode.commands.executeCommand('sqfLinter.disableRule', code);
      }
    }),
    vscode.languages.registerCodeActionsProvider(
      'sqf',
      {
        async provideCodeActions(doc, range, context) {
          flushPendingChange(doc);
          const only = context && context.only ? [context.only.value] : [];
          const res = await client.sendRequest('textDocument/codeAction', {
            textDocument: { uri: doc.uri.toString() },
            range: {
              start: { line: range.start.line, character: range.start.character },
              end: { line: range.end.line, character: range.end.character },
            },
            context: { only },
          });
          if (!Array.isArray(res)) return [];
          return res.map((item) => {
            const kind =
              item.kind === 'source.fixAll'
                ? vscode.CodeActionKind.SourceFixAll
                : vscode.CodeActionKind.QuickFix;
            const action = new vscode.CodeAction(item.title, kind);
            action.isPreferred = Boolean(item.isPreferred);
            if (item.edit && item.edit.changes) {
              const wsEdit = new vscode.WorkspaceEdit();
              for (const [uriStr, textEdits] of Object.entries(item.edit.changes)) {
                const targetUri = vscode.Uri.parse(uriStr);
                for (const te of textEdits) {
                  const r = new vscode.Range(
                    te.range.start.line,
                    te.range.start.character,
                    te.range.end.line,
                    te.range.end.character
                  );
                  wsEdit.replace(targetUri, r, te.newText);
                }
              }
              action.edit = wsEdit;
            }
            if (item.command && item.command.command) {
              action.command = {
                command: item.command.command,
                title: item.command.title || item.title,
                arguments: item.command.arguments || [],
              };
            }
            return action;
          });
        },
      },
      {
        providedCodeActionKinds: [
          vscode.CodeActionKind.QuickFix,
          vscode.CodeActionKind.SourceFixAll,
        ],
      }
    ),
    vscode.languages.registerHoverProvider('sqf', {
      async provideHover(doc, position) {
        flushAllPendingChanges();
        const res = await client.sendRequest('textDocument/hover', {
          textDocument: { uri: doc.uri.toString() },
          position: { line: position.line, character: position.character },
        });
        if (!res || !res.contents) return null;
        const md = new vscode.MarkdownString(res.contents.value || '');
        md.isTrusted = true;
        let range;
        if (res.range) {
          range = new vscode.Range(
            res.range.start.line,
            res.range.start.character,
            res.range.end.line,
            res.range.end.character
          );
        }
        return new vscode.Hover(md, range);
      },
    }),
    vscode.languages.registerDefinitionProvider('sqf', {
      async provideDefinition(doc, position) {
        flushAllPendingChanges();
        const res = await client.sendRequest('textDocument/definition', {
          textDocument: { uri: doc.uri.toString() },
          position: { line: position.line, character: position.character },
        });
        if (!res || !res.uri) return null;
        const range = new vscode.Range(
          res.range.start.line,
          res.range.start.character,
          res.range.end.line,
          res.range.end.character
        );
        return new vscode.Location(vscode.Uri.parse(res.uri), range);
      },
    }),
    vscode.languages.registerCompletionItemProvider(
      'sqf',
      {
        async provideCompletionItems(doc, position) {
          flushAllPendingChanges();
          const res = await client.sendRequest('textDocument/completion', {
            textDocument: { uri: doc.uri.toString() },
            position: { line: position.line, character: position.character },
          });
          const rawItems = Array.isArray(res) ? res : (res && res.items) || [];
          const isIncomplete = Array.isArray(res) ? false : Boolean(res && res.isIncomplete !== false);
          const mapped = rawItems.map((it) => {
            const ci = new vscode.CompletionItem(it.label, toLspCompletionKind(it.kind));
            ci.detail = it.detail;
            if (it.sortText) {
              ci.sortText = it.sortText;
            }
            if (it.documentation) {
              ci.documentation = new vscode.MarkdownString(it.documentation);
            }
            return ci;
          });
          return new vscode.CompletionList(mapped, isIncomplete);
        },
      },
      '_'
    ),
    vscode.languages.registerDocumentSemanticTokensProvider(
      'sqf',
      {
        async provideDocumentSemanticTokens(doc) {
          flushPendingChange(doc);
          const key = doc.uri.toString();
          const res = await client.sendRequest('textDocument/semanticTokens/full', {
            textDocument: { uri: key },
          });
          const data = res && Array.isArray(res.data) ? res.data : [];
          return new vscode.SemanticTokens(new Uint32Array(data));
        },
      },
      legend
    )
  );
}

function deactivate() {
  if (client) {
    client.stop();
    client = null;
  }
}

module.exports = { activate, deactivate };
