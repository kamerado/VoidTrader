// Monaco editor for strategy code. Loaded lazily (it is ~1 MB): import it through
// LazyCodeEditor in pages, never directly.

import * as monaco from "monaco-editor/editor/editor.api";
import "monaco-editor/features/register.all";
import "monaco-editor/languages/definitions/python/register";
import EditorWorker from "monaco-editor/editor/editor.worker?worker";
import { useEffect, useRef } from "react";

export interface EditorMarker {
  line: number;
  column?: number | null;
  message: string;
  severity?: "error" | "warning";
}

export interface CodeEditorProps {
  value: string;
  onChange: (value: string) => void;
  onSave?: () => void;
  markers?: EditorMarker[];
  /** Line to scroll to and highlight (e.g. where a run failed). */
  revealLine?: number | null;
  /** View only (users who may not write their own code). */
  readOnly?: boolean;
}

self.MonacoEnvironment = { getWorker: () => new EditorWorker() };

monaco.editor.defineTheme("voidtrader", {
  base: "vs-dark",
  inherit: true,
  rules: [
    { token: "comment", foreground: "6b7385", fontStyle: "italic" },
    { token: "keyword", foreground: "c792ea" },
    { token: "string", foreground: "a5d6a7" },
    { token: "number", foreground: "f6c177" },
  ],
  colors: {
    "editor.background": "#0f131a",
    "editor.foreground": "#d7dce5",
    "editorLineNumber.foreground": "#3a4352",
    "editorLineNumber.activeForeground": "#7d8696",
    "editor.lineHighlightBackground": "#151a23",
    "editor.selectionBackground": "#2a3a55",
    "editorGutter.background": "#0f131a",
    "editorWidget.background": "#151a23",
    "editorWidget.border": "#222a37",
    "editorSuggestWidget.background": "#151a23",
    "editorSuggestWidget.border": "#222a37",
    "editorSuggestWidget.selectedBackground": "#22304a",
  },
});

// ------------------------------------------------------------------ SDK completions

type Entry = [
  label: string,
  kind: "method" | "property" | "class",
  detail: string,
  insert?: string,
];

const SDK: Record<string, Entry[]> = {
  self: [
    ["orders", "property", "Send and cancel orders"],
    ["portfolio", "property", "Cash, equity and positions"],
    ["sizing", "property", "Position-size helpers"],
    ["schedule", "property", "Run code at set times"],
    ["log", "property", "Write to the run's log"],
    ["now", "property", "Current simulated time"],
    ["symbols", "property", "Symbols added so far"],
    [
      "add_instrument",
      "method",
      "add_instrument(symbol, exchange=None)",
      "add_instrument(${1:symbol})",
    ],
    [
      "subscribe_bars",
      "method",
      "subscribe_bars(symbol, timeframe='1d')",
      'subscribe_bars(${1:symbol}, ${2:"1h"})',
    ],
    [
      "history",
      "method",
      "history(symbol, n=100, timeframe=None) -> list[Bar]",
      "history(${1:symbol}, ${2:100})",
    ],
    ["price", "method", "price(symbol) -> float | None", "price(${1:symbol})"],
    ["plot", "method", "plot(name, value): a line on the report", 'plot(${1:"name"}, ${2:value})'],
  ],
  orders: [
    ["buy", "method", "buy(symbol, qty, limit=None)", "buy(${1:symbol}, ${2:qty})"],
    ["sell", "method", "sell(symbol, qty, limit=None)", "sell(${1:symbol}, ${2:qty})"],
    [
      "market",
      "method",
      "market(symbol, side, qty, tif=DAY, tag=None)",
      'market(${1:symbol}, ${2:"buy"}, ${3:qty})',
    ],
    [
      "limit",
      "method",
      "limit(symbol, side, qty, price, tif=GTC)",
      'limit(${1:symbol}, ${2:"buy"}, ${3:qty}, ${4:price})',
    ],
    [
      "stop",
      "method",
      "stop(symbol, side, qty, stop_price)",
      'stop(${1:symbol}, ${2:"sell"}, ${3:qty}, ${4:price})',
    ],
    ["stop_limit", "method", "stop_limit(symbol, side, qty, stop_price, limit_price)"],
    ["trailing_stop", "method", "trailing_stop(symbol, side, qty, percent=None, amount=None)"],
    [
      "bracket",
      "method",
      "bracket(symbol, side, qty, take_profit=None, stop_loss=None, limit_price=None)",
    ],
    ["oco", "method", "oco(symbol, side, qty, take_profit, stop_loss)"],
    ["cancel", "method", "cancel(order)"],
    ["cancel_all", "method", "cancel_all(symbol=None)"],
    ["close_position", "method", "close_position(symbol)", "close_position(${1:symbol})"],
    ["close_all", "method", "close_all()", "close_all()"],
    [
      "target_percent",
      "method",
      "target_percent(symbol, fraction)",
      "target_percent(${1:symbol}, ${2:0.5})",
    ],
    ["open", "property", "Open orders"],
  ],
  portfolio: [
    ["position", "method", "position(symbol) -> Position", "position(${1:symbol})"],
    ["positions", "method", "positions() -> list[Position]", "positions()"],
    ["cash", "property", "Cash balance"],
    ["equity", "property", "Cash + positions at market"],
    ["buying_power", "property", "What can still be spent"],
  ],
  sizing: [
    [
      "percent_of_equity",
      "method",
      "percent_of_equity(fraction, symbol=None) -> qty",
      "percent_of_equity(${1:0.5})",
    ],
    ["risk_based", "method", "risk_based(risk_fraction, stop_distance, symbol=None) -> qty"],
  ],
  schedule: [
    [
      "every_day",
      "method",
      "every_day(at, fn, tz='America/New_York', trading_days_only=True)",
      'every_day(${1:"15:55"}, ${2:self.rebalance})',
    ],
    ["every", "method", "every(minutes, fn)", "every(${1:60}, ${2:self.rebalance})"],
  ],
  log: [
    ["debug", "method", "debug(msg)", "debug(${1:msg})"],
    ["info", "method", "info(msg)", "info(${1:msg})"],
    ["warning", "method", "warning(msg)", "warning(${1:msg})"],
    ["error", "method", "error(msg)", "error(${1:msg})"],
  ],
};

const INDICATORS: Entry[] = [
  ["SMA", "class", "SMA(period): simple moving average", "SMA(${1:20})"],
  ["EMA", "class", "EMA(period): exponential moving average", "EMA(${1:20})"],
  ["RSI", "class", "RSI(period=14): relative strength 0-100", "RSI(${1:14})"],
  ["MACD", "class", "MACD(fast=12, slow=26, signal=9)", "MACD()"],
  ["BollingerBands", "class", "BollingerBands(period=20, k=2)", "BollingerBands()"],
  ["ATR", "class", "ATR(period=14): average true range (update with a bar)", "ATR(${1:14})"],
  ["VWAP", "class", "VWAP(): volume-weighted average price", "VWAP()"],
  ["Highest", "class", "Highest(period)", "Highest(${1:20})"],
  ["Lowest", "class", "Lowest(period)", "Lowest(${1:20})"],
  ["Stochastic", "class", "Stochastic(k=14, d=3)", "Stochastic()"],
  ["ADX", "class", "ADX(period=14): trend strength", "ADX()"],
];

const KINDS = {
  method: monaco.languages.CompletionItemKind.Method,
  property: monaco.languages.CompletionItemKind.Property,
  class: monaco.languages.CompletionItemKind.Class,
};

monaco.languages.registerCompletionItemProvider("python", {
  triggerCharacters: ["."],
  provideCompletionItems(model, position) {
    const before = model.getLineContent(position.lineNumber).slice(0, position.column - 1);
    const word = model.getWordUntilPosition(position);
    const range = new monaco.Range(
      position.lineNumber,
      word.startColumn,
      position.lineNumber,
      word.endColumn,
    );
    const m = /(?:^|[^\w.])self\.(?:(\w+)\.)?\w*$/.exec(before);
    let entries: Entry[] | undefined;
    if (m) entries = m[1] ? SDK[m[1]] : SDK.self;
    else if (!before.endsWith(".")) entries = INDICATORS;
    return {
      suggestions: (entries ?? []).map(([label, kind, detail, insert]) => ({
        label,
        kind: KINDS[kind],
        detail,
        insertText: insert ?? label,
        insertTextRules: insert
          ? monaco.languages.CompletionItemInsertTextRule.InsertAsSnippet
          : undefined,
        range,
      })),
    };
  },
});

// ------------------------------------------------------------------ component

export default function CodeEditor({
  value,
  onChange,
  onSave,
  markers,
  revealLine,
  readOnly = false,
}: CodeEditorProps) {
  const host = useRef<HTMLDivElement>(null);
  const editor = useRef<monaco.editor.IStandaloneCodeEditor | null>(null);
  const decorations = useRef<monaco.editor.IEditorDecorationsCollection | null>(null);
  // Callbacks change every render; the editor's listeners read the latest through refs.
  const latest = useRef({ onChange, onSave });
  useEffect(() => {
    latest.current = { onChange, onSave };
  });

  useEffect(() => {
    if (!host.current) return;
    const ed = monaco.editor.create(host.current, {
      value,
      language: "python",
      theme: "voidtrader",
      automaticLayout: true,
      minimap: { enabled: false },
      fontFamily: "ui-monospace, SFMono-Regular, Menlo, Consolas, monospace",
      fontSize: 13,
      tabSize: 4,
      insertSpaces: true,
      scrollBeyondLastLine: false,
      renderLineHighlight: "line",
      fixedOverflowWidgets: true,
      readOnly,
    });
    editor.current = ed;
    decorations.current = ed.createDecorationsCollection();
    const sub = ed.onDidChangeModelContent(() => latest.current.onChange(ed.getValue()));
    ed.addCommand(monaco.KeyMod.CtrlCmd | monaco.KeyCode.KeyS, () => latest.current.onSave?.());
    return () => {
      sub.dispose();
      ed.getModel()?.dispose();
      ed.dispose();
      editor.current = null;
    };
    // The editor is created once; later value changes go through the effect below.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    editor.current?.updateOptions({ readOnly });
  }, [readOnly]);

  // Outside changes (another strategy loaded, a template applied) replace the text.
  useEffect(() => {
    const ed = editor.current;
    if (ed && ed.getValue() !== value) ed.setValue(value);
  }, [value]);

  useEffect(() => {
    const model = editor.current?.getModel();
    if (!model) return;
    monaco.editor.setModelMarkers(
      model,
      "voidtrader",
      (markers ?? []).map((m) => {
        const line = Math.min(Math.max(1, m.line), model.getLineCount());
        return {
          startLineNumber: line,
          endLineNumber: line,
          startColumn: m.column ?? model.getLineFirstNonWhitespaceColumn(line) ?? 1,
          endColumn: model.getLineMaxColumn(line),
          message: m.message,
          severity:
            m.severity === "warning" ? monaco.MarkerSeverity.Warning : monaco.MarkerSeverity.Error,
        };
      }),
    );
  }, [markers, value]);

  useEffect(() => {
    const ed = editor.current;
    if (!ed || !decorations.current) return;
    if (!revealLine) {
      decorations.current.clear();
      return;
    }
    ed.revealLineInCenter(revealLine);
    decorations.current.set([
      {
        range: new monaco.Range(revealLine, 1, revealLine, 1),
        options: { isWholeLine: true, className: "editor-error-line" },
      },
    ]);
  }, [revealLine]);

  return <div ref={host} className="code-editor" />;
}
