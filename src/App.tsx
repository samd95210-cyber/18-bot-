import { useState } from 'react';
import { Check, Copy, Download, FileCode2 } from 'lucide-react';

export default function App() {
  const [copied, setCopied] = useState(false);

  const origin =
    typeof window !== 'undefined' ? window.location.origin : '';
  const downloadCommand = `curl -fsSL "${origin}/bot.py" -o bot.py`;

  const handleCopy = async () => {
    try {
      await navigator.clipboard.writeText(downloadCommand);
      setCopied(true);
      setTimeout(() => setCopied(false), 1800);
    } catch {
      setCopied(false);
    }
  };

  return (
    <main className="min-h-screen bg-slate-950 text-slate-100 flex items-center justify-center p-6">
      <div className="w-full max-w-xl rounded-xl border border-slate-800 bg-slate-900 p-6 space-y-5">
        <div className="flex items-center gap-3">
          <FileCode2 className="h-6 w-6 text-emerald-400 shrink-0" />
          <div>
            <h1 className="text-lg font-semibold text-white">
              bot.py — Standalone Download
            </h1>
            <p className="text-sm text-slate-400">
              Single-file pyTelegramBotAPI + SQLite Telegram bot.
            </p>
          </div>
        </div>

        <a
          href="/bot.py"
          download="bot.py"
          className="flex w-full items-center justify-center gap-2 rounded-lg bg-emerald-600 px-4 py-3 text-sm font-medium text-white hover:bg-emerald-500 transition-colors"
        >
          <Download className="h-4 w-4" />
          Download bot.py
        </a>

        <div className="space-y-2">
          <p className="text-xs font-medium uppercase tracking-wide text-slate-400">
            Single-Command Direct Download
          </p>
          <div className="flex items-center gap-2 rounded-lg border border-slate-800 bg-slate-950 px-3 py-2.5">
            <code className="flex-1 overflow-x-auto whitespace-nowrap font-mono text-xs text-sky-300">
              {downloadCommand}
            </code>
            <button
              type="button"
              onClick={handleCopy}
              className="inline-flex shrink-0 items-center gap-1 rounded-md bg-slate-800 px-2.5 py-1.5 text-xs font-medium text-slate-200 hover:bg-slate-700 transition-colors"
            >
              {copied ? (
                <>
                  <Check className="h-3.5 w-3.5 text-emerald-400" />
                  Copied
                </>
              ) : (
                <>
                  <Copy className="h-3.5 w-3.5" />
                  Copy
                </>
              )}
            </button>
          </div>
        </div>
      </div>
    </main>
  );
}
