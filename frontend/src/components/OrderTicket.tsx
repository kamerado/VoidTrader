import { useMutation } from "@tanstack/react-query";
import { useEffect, useState, type FormEvent } from "react";
import {
  ApiError,
  broker,
  type Instrument,
  type OrderType,
  type Side,
  type TimeInForce,
} from "../api";
import { describeOrder, useAccount, useBrokerConfig, useOrders, usePositions } from "../account";
import { formatDecimal } from "../format";
import { useQuote } from "../hooks";
import {
  committedToSells,
  marginNeeded,
  estimate,
  isDecimal,
  orderClassFor,
  qtyFromNotional,
  sessionNote,
  validateTicket,
} from "../ticket";
import { useToast } from "../toast";
import { CorporateEvents } from "./CorporateEvents";
import { MarketStatus, useMarketSession } from "./MarketStatus";

export const TICKET_PRICE_EVENT = "vt:ticket-price";
export const TICKET_SIDE_EVENT = "vt:ticket-side";

/** Ask the ticket to use a price (e.g. Alt+click on the chart). */
export function sendPriceToTicket(price: string) {
  window.dispatchEvent(new CustomEvent(TICKET_PRICE_EVENT, { detail: price }));
}

const TYPES: { value: OrderType; label: string }[] = [
  { value: "market", label: "Market" },
  { value: "limit", label: "Limit" },
  { value: "stop", label: "Stop" },
  { value: "stop_limit", label: "Stop lmt" },
  { value: "trailing_stop", label: "Trail" },
];

const TIF_LABEL: Record<TimeInForce, string> = {
  day: "Day",
  gtc: "Good 'til canceled",
  ioc: "Immediate or cancel",
  fok: "Fill or kill",
};

const money = (n: number | null) =>
  n === null
    ? "—"
    : n.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });

export function OrderTicket({ instrument }: { instrument: Instrument }) {
  const notify = useToast();
  const { account } = useAccount();
  const quote = useQuote(instrument.id);
  const { data: cfg } = useBrokerConfig();
  const { data: positions } = usePositions(account?.id);
  const { data: openOrders } = useOrders(account?.id, "open");

  const [side, setSide] = useState<Side>("buy");
  const [type, setType] = useState<OrderType>("market");
  const [mode, setMode] = useState<"qty" | "usd">("qty");
  const [amount, setAmount] = useState("");
  const [limit, setLimit] = useState("");
  const [stop, setStop] = useState("");
  const [tif, setTif] = useState<TimeInForce>("day");
  const [extendedHours, setExtendedHours] = useState(false);
  const [trailMode, setTrailMode] = useState<"pct" | "amt">("pct");
  const [trailValue, setTrailValue] = useState("");
  const [tpOn, setTpOn] = useState(false);
  const [tp, setTp] = useState("");
  const [slOn, setSlOn] = useState(false);
  const [sl, setSl] = useState("");
  const { data: session } = useMarketSession(instrument);
  const isStock = session?.calendar === "us_equity";

  // Chart Alt+click and keyboard shortcuts talk to the ticket through window events.
  useEffect(() => {
    const onPrice = (e: Event) => {
      const price = (e as CustomEvent<string>).detail;
      if (type === "stop") setStop(price);
      else {
        if (type === "market") setType("limit");
        setLimit(price);
      }
    };
    const onSide = (e: Event) => setSide((e as CustomEvent<Side>).detail);
    window.addEventListener(TICKET_PRICE_EVENT, onPrice);
    window.addEventListener(TICKET_SIDE_EVENT, onSide);
    return () => {
      window.removeEventListener(TICKET_PRICE_EVENT, onPrice);
      window.removeEventListener(TICKET_SIDE_EVENT, onSide);
    };
  }, [type]);

  const held = positions?.find((p) => p.instrument.id === instrument.id)?.qty ?? "0";
  const committed = committedToSells(openOrders ?? [], instrument.id);
  const committedCovers = committedToSells(openOrders ?? [], instrument.id, "buy");
  const short = Number(held) < 0;
  // What can be sold (long) or bought back (short) without opening the other way.
  const available = short
    ? String(Math.max(0, -Number(held) - committedCovers))
    : String(Math.max(0, Number(held) - committed));
  const isMargin = account?.type === "margin";
  const marginable = instrument.marginable && instrument.asset_class !== "crypto";
  const buyingPower = account
    ? Number(isMargin && !marginable ? account.non_marginable_buying_power : account.buying_power)
    : null;
  const marginCtx =
    account && cfg
      ? {
          accountType: account.type,
          leverage: account.leverage,
          excess: Number(account.non_marginable_buying_power),
          cfg,
          instrument,
        }
      : undefined;
  // Sell with nothing to sell = a short sale; buy while short = a cover.
  const closing = side === "sell" ? Number(held) > 0 : short;
  const actionLabel =
    side === "sell"
      ? closing
        ? "Sell"
        : isMargin
          ? "Sell short"
          : "Sell"
      : closing
        ? "Buy to cover"
        : "Buy";

  // "$" mode converts a cash amount into a lot-rounded quantity at the expected price.
  const refPrice =
    type === "limit" || type === "stop_limit"
      ? limit
      : type === "stop"
        ? stop
        : ((side === "buy" ? quote?.ask : quote?.bid) ?? ""); // trailing: starts at the touch
  const qty =
    mode === "usd"
      ? isDecimal(refPrice)
        ? qtyFromNotional(amount, refPrice, instrument.lot_size)
        : ""
      : amount;

  // Exits: a buy (market/limit) can carry a take-profit and/or stop-loss (bracket/OTO);
  // a sell limit can carry a stop-loss (OCO) to protect a position you hold.
  const exitsAllowed = side === "buy" && (type === "market" || type === "limit");
  const ocoAllowed = side === "sell" && type === "limit" && Number(held) > 0;
  // Extended hours: stocks only, limit orders with DAY/GTC.
  const extendedAllowed = isStock && type === "limit" && (tif === "day" || tif === "gtc");
  const input = {
    side,
    type,
    qty,
    limit,
    stop,
    quote,
    cfg,
    assetClass: instrument.asset_class,
    session: session?.state,
    extendedHours: extendedAllowed && extendedHours,
    trail: { mode: trailMode, value: trailValue },
    exits: {
      tp: exitsAllowed && tpOn ? tp : undefined,
      sl: (exitsAllowed || ocoAllowed) && slOn ? sl : undefined,
    },
  };
  const orderClass = orderClassFor(input);
  const note = sessionNote(input);
  const est = estimate(input);
  const problem = account
    ? validateTicket(input, {
        lot: instrument.lot_size,
        minQty: instrument.min_qty,
        tick: instrument.tick_size,
        available: side === "sell" && !isMargin ? available : null,
        buyingPower,
        position: {
          held: Number(held),
          committedSells: committed,
          committedCovers,
        },
        margin: marginCtx,
      })
    : "No paper account selected.";
  const tifOptions: TimeInForce[] =
    type === "stop" || type === "stop_limit" || type === "trailing_stop" || orderClass !== "simple"
      ? ["day", "gtc"]
      : ["day", "gtc", "ioc", "fok"];

  const place = useMutation({
    mutationFn: () =>
      broker.placeOrder({
        account_id: account!.id,
        instrument_id: instrument.id,
        side,
        type,
        qty,
        tif: tifOptions.includes(tif) ? tif : "day",
        limit_price: type === "limit" || type === "stop_limit" ? limit : undefined,
        stop_price: type === "stop" || type === "stop_limit" ? stop : undefined,
        client_order_id: crypto.randomUUID(), // makes double-submits harmless
        source: "ui",
        extended_hours: orderClass === "simple" && extendedAllowed && extendedHours,
        trail_amount: type === "trailing_stop" && trailMode === "amt" ? trailValue : undefined,
        trail_percent: type === "trailing_stop" && trailMode === "pct" ? trailValue : undefined,
        order_class: orderClass,
        take_profit: input.exits.tp ? { limit_price: input.exits.tp } : undefined,
        stop_loss: input.exits.sl ? { stop_price: input.exits.sl } : undefined,
      }),
    onSuccess: (order) => {
      setAmount("");
      if (order.type !== "market" || order.order_class !== "simple")
        notify(
          "info",
          order.order_class === "simple"
            ? "Order working"
            : `${order.order_class.toUpperCase()} placed`,
          describeOrder(order),
        );
    },
    onError: (err) =>
      notify("error", "Order rejected", err instanceof ApiError ? err.message : String(err)),
  });

  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (!problem && !place.isPending) place.mutate();
  };

  const fill = (setter: (v: string) => void, value: string | null | undefined) => () =>
    value && setter(value);
  const pct = (bps: string | undefined) => (bps ? `${Number(bps) / 100}%` : "");
  const feeLabel =
    instrument.asset_class === "crypto"
      ? `${pct(est.liquidity === "maker" ? cfg?.crypto_maker_bps : cfg?.crypto_taker_bps)} ${est.liquidity ?? ""}`
      : "commission-free";

  return (
    <form className={`panel ticket ticket-${side}`} onSubmit={submit} aria-label="Order ticket">
      {isStock && <MarketStatus instrument={instrument} compact />}
      {isStock && <CorporateEvents instrument={instrument} />}
      <div className="seg seg-side" role="group" aria-label="Side">
        {(["buy", "sell"] as const).map((s) => (
          <button
            key={s}
            type="button"
            className={side === s ? `on ${s}` : ""}
            aria-pressed={side === s}
            onClick={() => setSide(s)}
          >
            {s === "buy" ? "Buy" : "Sell"}
          </button>
        ))}
      </div>

      <div className="seg seg-type" role="group" aria-label="Order type">
        {TYPES.map((t) => (
          <button
            key={t.value}
            type="button"
            className={type === t.value ? "on" : ""}
            aria-pressed={type === t.value}
            onClick={() => setType(t.value)}
          >
            {t.label}
          </button>
        ))}
      </div>

      <label className="field">
        <span>
          {mode === "qty" ? "Quantity" : `Amount (${instrument.currency})`}
          <button
            type="button"
            className="link-btn"
            onClick={() => {
              setMode(mode === "qty" ? "usd" : "qty");
              setAmount("");
            }}
          >
            {mode === "qty" ? `use ${instrument.currency}` : "use quantity"}
          </button>
        </span>
        <div className="input-row">
          <input
            inputMode="decimal"
            autoComplete="off"
            value={amount}
            placeholder="0"
            aria-label={mode === "qty" ? "Quantity" : "Amount"}
            onChange={(e) => setAmount(e.target.value.replace(",", "."))}
          />
          {closing && mode === "qty" && Number(available) > 0 && (
            <button type="button" className="chip-btn" onClick={() => setAmount(available)}>
              Max
            </button>
          )}
        </div>
        <small className="muted">
          {mode === "usd"
            ? `≈ ${qty ? formatDecimal(qty) : "0"} ${instrument.base_currency ?? "shares"}`
            : closing
              ? `${short ? "Short" : "Available"}: ${formatDecimal(available)}`
              : side === "sell" && isMargin
                ? instrument.shortable && marginable
                  ? `Short sale · ${instrument.easy_to_borrow ? "easy" : "hard"} to borrow (${instrument.easy_to_borrow ? cfg?.borrow_rate_etb : cfg?.borrow_rate_htb}%/yr fee)`
                  : "Not shortable"
                : side === "sell"
                  ? "Available: 0"
                  : `Lot size ${instrument.lot_size}`}
        </small>
      </label>

      {type === "trailing_stop" && (
        <label className="field">
          <span>
            Trail by {trailMode === "pct" ? "percent" : `amount (${instrument.currency})`}
            <button
              type="button"
              className="link-btn"
              onClick={() => setTrailMode(trailMode === "pct" ? "amt" : "pct")}
            >
              {trailMode === "pct" ? "use amount" : "use %"}
            </button>
          </span>
          <input
            inputMode="decimal"
            autoComplete="off"
            value={trailValue}
            placeholder={trailMode === "pct" ? "e.g. 5" : "e.g. 2.50"}
            aria-label="Trail by"
            onChange={(e) => setTrailValue(e.target.value.replace(",", "."))}
          />
          <small className="muted">
            {est.price !== null
              ? `Stop starts ≈ ${formatDecimal(est.price.toFixed(Math.min(8, instrument.tick_size.split(".")[1]?.length ?? 2)))} and follows the ${side === "sell" ? "bid up" : "ask down"}`
              : `The stop follows the ${side === "sell" ? "bid up" : "ask down"}, never back`}
          </small>
        </label>
      )}

      {(type === "stop" || type === "stop_limit") && (
        <label className="field">
          <span>Stop price</span>
          <div className="input-row">
            <input
              inputMode="decimal"
              autoComplete="off"
              value={stop}
              placeholder={quote?.last ?? ""}
              aria-label="Stop price"
              onChange={(e) => setStop(e.target.value.replace(",", "."))}
            />
            <button type="button" className="chip-btn" onClick={fill(setStop, quote?.last)}>
              Last
            </button>
          </div>
        </label>
      )}
      {(type === "limit" || type === "stop_limit") && (
        <label className="field">
          <span>Limit price</span>
          <div className="input-row">
            <input
              inputMode="decimal"
              autoComplete="off"
              value={limit}
              placeholder={(side === "buy" ? quote?.bid : quote?.ask) ?? ""}
              aria-label="Limit price"
              onChange={(e) => setLimit(e.target.value.replace(",", "."))}
            />
            <button type="button" className="chip-btn" onClick={fill(setLimit, quote?.bid)}>
              Bid
            </button>
            <button type="button" className="chip-btn" onClick={fill(setLimit, quote?.ask)}>
              Ask
            </button>
          </div>
        </label>
      )}

      {(exitsAllowed || ocoAllowed) && (
        <fieldset className="exits">
          <legend>
            {exitsAllowed ? "Exits (bracket)" : "Protect with a stop (OCO)"}
            <span className="muted small"> — activate when filled; one cancels the other</span>
          </legend>
          {exitsAllowed && (
            <div className="exit-row">
              <label className="check">
                <input type="checkbox" checked={tpOn} onChange={(e) => setTpOn(e.target.checked)} />
                Take profit
              </label>
              <input
                inputMode="decimal"
                autoComplete="off"
                value={tp}
                disabled={!tpOn}
                aria-label="Take-profit price"
                placeholder="limit"
                onChange={(e) => setTp(e.target.value.replace(",", "."))}
              />
            </div>
          )}
          <div className="exit-row">
            <label className="check">
              <input type="checkbox" checked={slOn} onChange={(e) => setSlOn(e.target.checked)} />
              Stop loss
            </label>
            <input
              inputMode="decimal"
              autoComplete="off"
              value={sl}
              disabled={!slOn}
              aria-label="Stop-loss price"
              placeholder="stop"
              onChange={(e) => setSl(e.target.value.replace(",", "."))}
            />
          </div>
        </fieldset>
      )}

      <label className="field">
        <span>Time in force</span>
        <select
          value={tifOptions.includes(tif) ? tif : "day"}
          onChange={(e) => setTif(e.target.value as TimeInForce)}
        >
          {tifOptions.map((t) => (
            <option key={t} value={t}>
              {TIF_LABEL[t]}
            </option>
          ))}
        </select>
      </label>

      {isStock && (
        <label
          className={`check ${extendedAllowed ? "" : "disabled"}`}
          title="Also trade 04:00–09:30 and 16:00–20:00 ET. Limit orders only; spreads are wider and liquidity thinner."
        >
          <input
            type="checkbox"
            checked={extendedAllowed && extendedHours}
            disabled={!extendedAllowed}
            onChange={(e) => setExtendedHours(e.target.checked)}
          />
          Extended hours <span className="muted small">(limit, Day/GTC)</span>
        </label>
      )}

      <dl className="estimate">
        <dt>Bid / Ask</dt>
        <dd>
          {formatDecimal(quote?.bid)} / {formatDecimal(quote?.ask)}
        </dd>
        <dt>Est. price</dt>
        <dd>{est.price === null ? "—" : formatDecimal(String(est.price))}</dd>
        <dt>Est. fee</dt>
        <dd>
          {money(est.fee)} <span className="muted small">{feeLabel}</span>
        </dd>
        <dt>{side === "buy" ? "Est. cost" : "Est. proceeds"}</dt>
        <dd className="strong">{money(est.total)}</dd>
        {isMargin && !closing && marginCtx && account?.leverage !== "cash" && (
          <>
            <dt title="Equity this position ties up under your current leverage">Margin req.</dt>
            <dd>{money(marginNeeded(input, marginCtx))}</dd>
          </>
        )}
        <dt>Buying power</dt>
        <dd>{money(buyingPower)}</dd>
      </dl>

      {note && !problem && <p className="ticket-note">{note}</p>}
      {problem && amount && (
        <p className="ticket-problem" role="alert">
          {problem}
        </p>
      )}

      <button
        type="submit"
        className={`btn-submit ${side}`}
        disabled={!!problem || place.isPending}
      >
        {place.isPending
          ? "Sending…"
          : `${actionLabel} ${qty ? formatDecimal(qty) : ""} ${instrument.symbol}`}
      </button>
      <p className="muted small ticket-hint">
        Alt+click the chart to set a price · <kbd>B</kbd>/<kbd>S</kbd> switch side
      </p>
    </form>
  );
}
