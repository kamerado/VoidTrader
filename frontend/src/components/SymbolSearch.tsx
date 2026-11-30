import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { api, type Instrument } from "../api";
import { ASSET_CLASS_LABEL } from "../format";
import { useDebounced } from "../useDebounced";

/** Compact search box with a results dropdown. */
export function SymbolSearch({
  placeholder = "Add symbol…",
  onPick,
}: {
  placeholder?: string;
  onPick: (instrument: Instrument) => void;
}) {
  const [text, setText] = useState("");
  const [open, setOpen] = useState(false);
  const q = useDebounced(text.trim(), 150);
  const { data } = useQuery({
    queryKey: ["instruments", q, "", 8],
    queryFn: ({ signal }) => api.searchInstruments({ q, limit: 8 }, signal),
    enabled: q.length > 0,
  });

  const pick = (inst: Instrument) => {
    onPick(inst);
    setText("");
    setOpen(false);
  };

  return (
    <div className="symbol-search">
      <input
        type="search"
        value={text}
        placeholder={placeholder}
        aria-label={placeholder}
        onChange={(e) => {
          setText(e.target.value);
          setOpen(true);
        }}
        onFocus={() => setOpen(true)}
        onBlur={() => setTimeout(() => setOpen(false), 150)}
        onKeyDown={(e) => {
          if (e.key === "Escape") setOpen(false);
          if (e.key === "Enter" && data?.[0]) pick(data[0]);
        }}
      />
      {open && q && data && data.length > 0 && (
        <ul className="search-results" role="listbox">
          {data.map((i) => (
            <li key={i.id} role="option" aria-selected={false}>
              <button type="button" onMouseDown={(e) => e.preventDefault()} onClick={() => pick(i)}>
                <span className="sym">{i.symbol}</span>
                <span className="name">{i.name}</span>
                <span className={`tag tag-${i.asset_class}`}>{ASSET_CLASS_LABEL[i.asset_class]}</span>
              </button>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
