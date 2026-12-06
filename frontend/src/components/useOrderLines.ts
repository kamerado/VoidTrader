// Working orders and the position's average cost drawn as price lines on the chart.
// Drag an order line to change its price (sends a replace); Alt+click sets the ticket price.

import { useQueryClient } from "@tanstack/react-query";
import { LineStyle, type IChartApi, type IPriceLine, type ISeriesApi } from "lightweight-charts";
import { useEffect, useRef, type RefObject } from "react";
import { ApiError, broker, type Instrument, type Order } from "../api";
import { describeOrder, useAccount, useOrders, usePositions } from "../account";
import { formatDecimal } from "../format";
import { roundToStep } from "../ticket";
import { useToast } from "../toast";
import { sendPriceToTicket } from "./OrderTicket";

const GRAB_PX = 6;
const BUY = "#26a69a";
const SELL = "#ef5350";
const HELD = "#8a93a6"; // bracket legs waiting for the entry to fill

interface ChartRefs {
  chart: IChartApi;
  candles: ISeriesApi<"Candlestick">;
}

interface OrderLine {
  line: IPriceLine;
  order: Order;
  field: "limit_price" | "stop_price";
  price: number;
}

const label = (o: Order, field: OrderLine["field"]) => {
  const kind = o.type === "trailing_stop" ? "TRAIL" : field === "stop_price" ? "STP" : "LMT";
  const what = o.parent_id
    ? field === "stop_price"
      ? "SL"
      : "TP"
    : o.side === "buy"
      ? o.position_effect === "close"
        ? "COVER"
        : "BUY"
      : o.position_effect === "open"
        ? "SHORT"
        : "SELL";
  const qty = formatDecimal(String(Number(o.qty) - Number(o.filled_qty)));
  return `${what} ${kind} ${qty}${o.status === "held" ? " (held)" : ""}`;
};

export function useOrderLines(
  refs: RefObject<ChartRefs | null>,
  container: RefObject<HTMLDivElement | null>,
  instrument: Instrument,
): void {
  const qc = useQueryClient();
  const notify = useToast();
  const { accountId } = useAccount();
  const { data: open } = useOrders(accountId, "open");
  const { data: positions } = usePositions(accountId);
  const lines = useRef<OrderLine[]>([]);
  const extra = useRef<IPriceLine[]>([]);

  // Draw / redraw lines whenever orders or positions change.
  useEffect(() => {
    const r = refs.current;
    if (!r) return;
    for (const l of lines.current) r.candles.removePriceLine(l.line);
    for (const l of extra.current) r.candles.removePriceLine(l);
    lines.current = [];
    extra.current = [];
    for (const o of open ?? []) {
      if (o.instrument_id !== instrument.id) continue;
      for (const field of ["stop_price", "limit_price"] as const) {
        const value = o[field];
        if (!value || (field === "stop_price" && o.triggered)) continue;
        const price = Number(value);
        const line = r.candles.createPriceLine({
          price,
          color: o.status === "held" ? HELD : o.side === "buy" ? BUY : SELL,
          lineWidth: 1,
          lineStyle: field === "stop_price" ? LineStyle.SparseDotted : LineStyle.Dashed,
          axisLabelVisible: true,
          title: label(o, field),
        });
        // Trailing stops move by themselves: draw them, but don't make them draggable.
        if (o.type !== "trailing_stop") lines.current.push({ line, order: o, field, price });
        else extra.current.push(line);
      }
    }
    const pos = positions?.find((p) => p.instrument.id === instrument.id);
    if (pos) {
      extra.current.push(
        r.candles.createPriceLine({
          price: Number(pos.avg_price),
          color: "#8a93a6",
          lineWidth: 1,
          lineStyle: LineStyle.Solid,
          axisLabelVisible: true,
          title:
            Number(pos.qty) < 0
              ? `SHORT AVG ${formatDecimal(pos.qty.replace("-", ""))}`
              : `AVG ${formatDecimal(pos.qty)}`,
        }),
      );
    }
  }, [refs, open, positions, instrument.id]);

  // Dragging and Alt+click.
  useEffect(() => {
    const el = container.current;
    if (!el) return;
    let drag: { l: OrderLine; price: string } | null = null;

    const yOf = (e: PointerEvent | MouseEvent) => e.clientY - el.getBoundingClientRect().top;
    const inMainPane = (y: number) => {
      const pane = refs.current?.chart.panes()[0];
      return !pane || y <= pane.getHeight();
    };
    const near = (y: number) => {
      const r = refs.current;
      if (!r) return null;
      let best: OrderLine | null = null;
      let bestDist = GRAB_PX;
      for (const l of lines.current) {
        const c = r.candles.priceToCoordinate(l.price);
        if (c !== null && Math.abs(c - y) <= bestDist) {
          best = l;
          bestDist = Math.abs(c - y);
        }
      }
      return best;
    };
    const priceAt = (y: number) => {
      const p = refs.current?.candles.coordinateToPrice(y);
      return p == null ? null : roundToStep(p, instrument.tick_size);
    };
    const setPanning = (on: boolean) =>
      refs.current?.chart.applyOptions({ handleScroll: on, handleScale: on });

    const onDown = (e: PointerEvent) => {
      if (e.button !== 0 || e.altKey) return;
      const l = near(yOf(e));
      if (!l) return;
      drag = { l, price: String(l.price) };
      setPanning(false); // pointer events arrive before the chart's mouse handlers
      el.setPointerCapture(e.pointerId);
      e.preventDefault();
    };
    const onMove = (e: PointerEvent) => {
      const y = yOf(e);
      if (!drag) {
        el.style.cursor = near(y) ? "ns-resize" : "";
        return;
      }
      const price = priceAt(y);
      if (price === null || Number(price) <= 0) return;
      drag.price = price;
      drag.l.line.applyOptions({
        price: Number(price),
        title: `${label(drag.l.order, drag.l.field)} → ${formatDecimal(price)}`,
      });
    };
    const onUp = (e: PointerEvent) => {
      if (!drag) return;
      const { l, price } = drag;
      drag = null;
      setPanning(true);
      el.releasePointerCapture?.(e.pointerId);
      if (Number(price) === l.price) return;
      broker
        .replaceOrder(l.order.id, { [l.field]: price })
        .then((o) => notify("info", "Order moved", describeOrder(o)))
        .catch((err) => {
          notify(
            "error",
            "Couldn't move order",
            err instanceof ApiError ? err.message : String(err),
          );
          l.line.applyOptions({ price: l.price, title: label(l.order, l.field) }); // snap back
        })
        .finally(() => qc.invalidateQueries({ queryKey: ["orders", l.order.account_id] }));
    };
    const onClick = (e: MouseEvent) => {
      if (!e.altKey) return;
      const y = yOf(e);
      if (!inMainPane(y)) return;
      const price = priceAt(y);
      if (price && Number(price) > 0) sendPriceToTicket(price);
    };

    el.addEventListener("pointerdown", onDown, true);
    el.addEventListener("pointermove", onMove);
    el.addEventListener("pointerup", onUp);
    el.addEventListener("click", onClick);
    return () => {
      el.removeEventListener("pointerdown", onDown, true);
      el.removeEventListener("pointermove", onMove);
      el.removeEventListener("pointerup", onUp);
      el.removeEventListener("click", onClick);
    };
  }, [refs, container, instrument.tick_size, notify, qc]);
}
