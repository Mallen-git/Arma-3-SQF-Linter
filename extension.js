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
    ignoredFiles: cfg.get('ignoredFiles', ['cba_settings.sqf']),
    hemttCompatibility,
    hemttCompatibilityActive: resolveHemttCompatibility(hemttCompatibility),
  };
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
