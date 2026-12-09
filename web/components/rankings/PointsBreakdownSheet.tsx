"use client";

import React, { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { AnimatePresence, motion, useReducedMotion } from "framer-motion";
import { ArrowUpRight, CalendarClock, X } from "lucide-react";
import { DenseLink } from "@/components/DenseLink";
import { PlayerAvatar } from "@/components/PlayerAvatar";
import { Flag } from "@/components/Flag";
import type {
  PlayerPointsBreakdownResult,
  PointsBreakdownItem,
} from "@/lib/server/points-breakdown";

export type SheetPlayerSeed = {
  playerId: number;
  slug: string;
  name: string;
  nameZh: string | null;
  countryCode: string;
  avatarFile: string | null;
  rank: number;
  points: number;
};

type PointsBreakdownApiResponse = {
  code: number;
  message: string;
  data: PlayerPointsBreakdownResult;
};

interface PointsBreakdownSheetProps {
  player: SheetPlayerSeed | null;
  snapshotId?: number | null;
  onClose: () => void;
}

const breakdownCache = new Map<string, PlayerPointsBreakdownResult>();
const inflightRequests = new Map<string, Promise<PlayerPointsBreakdownResult>>();

function getCacheKey(slug: string, snapshotId?: number | null): string {
  return `${slug}:${snapshotId ?? "latest"}`;
}

export function fetchPointsBreakdown(
  slug: string,
  snapshotId?: number | null,
): Promise<PlayerPointsBreakdownResult> {
  const cacheKey = getCacheKey(slug, snapshotId);
  const cached = breakdownCache.get(cacheKey);
  if (cached) {
    return Promise.resolve(cached);
  }

  const existing = inflightRequests.get(cacheKey);
  if (existing) {
    return existing;
  }

  const query = snapshotId ? `?snapshot_id=${snapshotId}` : "";
  const request = fetch(`/api/v1/players/${encodeURIComponent(slug)}/points-breakdown${query}`)
    .then(async (res) => {
      const json = (await res.json()) as PointsBreakdownApiResponse;
      if (!res.ok || json.code !== 0) {
        throw new Error(json.message || "加载积分明细失败");
      }
      breakdownCache.set(cacheKey, json.data);
      return json.data;
    })
    .finally(() => {
      inflightRequests.delete(cacheKey);
    });

  inflightRequests.set(cacheKey, request);
  return request;
}

export function prefetchPointsBreakdown(slug: string, snapshotId?: number | null): void {
  const cacheKey = getCacheKey(slug, snapshotId);
  if (breakdownCache.has(cacheKey) || inflightRequests.has(cacheKey)) {
    return;
  }
  void fetchPointsBreakdown(slug, snapshotId).catch(() => {
    // Ignore prefetch errors; explicit open will handle and show retry UI.
  });
}

function formatRankingDate(dateStr: string | null | undefined, weekStr: string | null | undefined): string {
  const parts: string[] = [];
  if (weekStr) {
    const m = weekStr.match(/Week\s*(\d+),\s*(\d{4})/i);
    parts.push(m ? `${m[2]}年第${m[1]}周` : weekStr);
  }
  if (dateStr) {
    parts.push(dateStr);
  }
  return parts.join(" · ");
}

const BreakdownRow = React.memo(function BreakdownRow({
  item,
  index,
  isCounting,
  onNavigate,
}: {
  item: PointsBreakdownItem;
  index: number;
  isCounting: boolean;
  onNavigate: () => void;
}) {
  const isZpp = (item.position ?? "").toUpperCase() === "ZPP";
  const title = item.eventNameZh || item.eventName;
  const positionLabel = item.positionZh || item.position;
  const showExpiringSoon = item.isExpiringSoon && isCounting;

  return (
    <div
      className={
        isCounting
          ? "flex items-center gap-2.5 border-b border-brand-deep/10 px-3.5 py-2.5 last:border-b-0"
          : "flex items-center gap-2.5 border-b border-slate-200/80 px-3.5 py-2.5 last:border-b-0"
      }
    >
      <div
        className={
          isCounting
            ? isZpp
              ? "flex h-5 w-5 shrink-0 items-center justify-center rounded-full bg-red-100 text-[11px] font-bold text-red-700 tabular-nums"
              : "flex h-5 w-5 shrink-0 items-center justify-center rounded-full bg-brand-mist/70 text-[11px] font-bold text-brand-deep tabular-nums"
            : "flex h-5 w-5 shrink-0 items-center justify-center rounded-full bg-slate-200/90 text-[11px] font-semibold text-slate-500 tabular-nums"
        }
      >
        {index + 1}
      </div>

      <div className="min-w-0 flex-1">
        <div className="flex items-start gap-1">
          {item.eventId ? (
            <DenseLink
              href={`/events/${item.eventId}`}
              onClick={onNavigate}
              className={
                isCounting
                  ? "group inline-flex items-baseline gap-0.5 text-body font-bold leading-snug text-text-primary hover:text-brand-deep transition-colors"
                  : "group inline-flex items-baseline gap-0.5 text-caption font-semibold leading-snug text-slate-600 hover:text-brand-deep transition-colors"
              }
            >
              <span className="break-words">{title}</span>
              <ArrowUpRight
                size={13}
                className="inline shrink-0 self-center text-text-tertiary group-hover:text-brand-deep"
              />
            </DenseLink>
          ) : (
            <span
              className={
                isCounting
                  ? "text-body font-bold leading-snug text-text-primary break-words"
                  : "text-caption font-semibold leading-snug text-slate-600 break-words"
              }
            >
              {title}
            </span>
          )}
        </div>

        {(positionLabel || item.expiresOn) && (
          <div className="mt-1 flex flex-wrap items-center gap-x-1.5 gap-y-0.5 text-micro leading-snug text-text-tertiary">
            {positionLabel && (
              <span
                className={
                  isZpp
                    ? "font-bold text-red-600"
                    : isCounting
                      ? "font-medium text-text-secondary"
                      : "font-medium text-slate-500"
                }
              >
                {positionLabel}
              </span>
            )}

            {positionLabel && item.expiresOn && (
              <span aria-hidden="true" className="text-text-tertiary/60">
                ·
              </span>
            )}

            {item.expiresOn && (
              <span
                className={
                  showExpiringSoon
                    ? "inline-flex items-center gap-0.5 font-semibold text-amber-700 tabular-nums"
                    : "tabular-nums"
                }
              >
                {showExpiringSoon && <CalendarClock size={11} className="shrink-0" />}
                <span>{item.expiresOn} 到期</span>
              </span>
            )}
          </div>
        )}
      </div>

      <div className="shrink-0 pl-2 text-right">
        <span
          className={
            isCounting
              ? isZpp
                ? "text-body-lg font-bold text-red-600 tabular-nums"
                : "text-body-lg font-bold text-brand-deep tabular-nums"
              : "text-body font-semibold text-slate-500 tabular-nums"
          }
        >
          {item.points.toLocaleString()}
        </span>
      </div>
    </div>
  );
});

export default function PointsBreakdownSheet({
  player,
  snapshotId,
  onClose,
}: PointsBreakdownSheetProps) {
  const prefersReducedMotion = useReducedMotion();
  const [mounted, setMounted] = useState(false);
  const [fetchedEntry, setFetchedEntry] = useState<{
    key: string;
    data: PlayerPointsBreakdownResult;
  } | null>(null);
  const [errorEntry, setErrorEntry] = useState<{ key: string; message: string } | null>(null);
  const [showSkeleton, setShowSkeleton] = useState(false);
  const [reloadNonce, setReloadNonce] = useState(0);

  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;

  useEffect(() => {
    setMounted(true);
  }, []);

  const isOpen = Boolean(player);
  const cacheKey = player ? getCacheKey(player.slug, snapshotId) : null;

  useEffect(() => {
    if (!isOpen) return;

    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") onCloseRef.current();
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => {
      window.removeEventListener("keydown", handleKeyDown);
    };
  }, [isOpen]);

  useEffect(() => {
    if (!player || !cacheKey) {
      setShowSkeleton(false);
      return;
    }

    const cached = breakdownCache.get(cacheKey);
    if (cached) {
      setFetchedEntry({ key: cacheKey, data: cached });
      setErrorEntry(null);
      setShowSkeleton(false);
      return;
    }

    let canceled = false;
    setErrorEntry(null);
    setShowSkeleton(false);

    // Delay skeleton by 120ms so fast responses avoid a jarring skeleton flash.
    const skeletonTimer = window.setTimeout(() => {
      if (!canceled) setShowSkeleton(true);
    }, 120);

    fetchPointsBreakdown(player.slug, snapshotId)
      .then((result) => {
        if (canceled) return;
        setFetchedEntry({ key: cacheKey, data: result });
        setShowSkeleton(false);
      })
      .catch((err: unknown) => {
        if (canceled) return;
        setErrorEntry({
          key: cacheKey,
          message: err instanceof Error ? err.message : "加载积分明细失败",
        });
        setShowSkeleton(false);
      })
      .finally(() => {
        window.clearTimeout(skeletonTimer);
      });

    return () => {
      canceled = true;
      window.clearTimeout(skeletonTimer);
    };
  }, [player, cacheKey, snapshotId, reloadNonce]);

  if (!mounted) return null;

  const cachedNow = cacheKey ? breakdownCache.get(cacheKey) ?? null : null;
  const activeData =
    cachedNow ?? (cacheKey && fetchedEntry?.key === cacheKey ? fetchedEntry.data : null);
  const activeError =
    cacheKey && errorEntry?.key === cacheKey ? errorEntry.message : null;
  const isWaiting = Boolean(player && !activeData && !activeError);

  const displayName = player ? player.nameZh?.trim() || player.name : "";
  const totalPoints = activeData?.snapshot?.points ?? player?.points ?? 0;
  const rank = activeData?.snapshot?.rank ?? player?.rank ?? 0;
  const snapshotSubtitle = formatRankingDate(
    activeData?.snapshot?.rankingDate,
    activeData?.snapshot?.rankingWeek,
  );

  return createPortal(
    <AnimatePresence>
      {player && (
        <div
          key="points-breakdown-portal"
          className="fixed inset-0 z-[100] flex items-end justify-center sm:items-center sm:p-4"
          role="dialog"
          aria-modal="true"
          aria-label={`${displayName} 积分明细`}
        >
          <motion.div
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
            exit={{ opacity: 0 }}
            transition={{ duration: prefersReducedMotion ? 0.01 : 0.18, ease: "easeOut" }}
            className="absolute inset-0 bg-slate-900/45"
            onClick={() => onCloseRef.current()}
          />

          <motion.div
            initial={
              prefersReducedMotion
                ? { opacity: 0 }
                : { y: "100%", opacity: 0.7 }
            }
            animate={
              prefersReducedMotion
                ? { opacity: 1 }
                : { y: 0, opacity: 1 }
            }
            exit={
              prefersReducedMotion
                ? { opacity: 0 }
                : { y: "100%", opacity: 0.7 }
            }
            transition={{
              duration: prefersReducedMotion ? 0.01 : 0.24,
              ease: [0.22, 1, 0.36, 1],
            }}
            className="relative flex h-[76dvh] max-h-[680px] w-full max-w-lg flex-col overflow-hidden rounded-t-2xl bg-[#f4f7fb] shadow-2xl will-change-transform sm:h-[72dvh] sm:rounded-2xl"
          >
            {/* Header */}
            <div className="flex shrink-0 items-center justify-between gap-3 border-b border-border-subtle bg-white px-4 py-3.5">
              <div className="flex min-w-0 items-center gap-3">
                <PlayerAvatar player={player} size="sm" />
                <div className="min-w-0">
                  <div className="flex items-center gap-1.5">
                    <h2 className="truncate text-body-lg font-bold text-text-primary leading-tight">
                      {displayName}
                    </h2>
                    {player.countryCode && (
                      <Flag code={player.countryCode} className="shrink-0 scale-90 origin-center" />
                    )}
                    <span className="shrink-0 rounded-full bg-brand-mist/70 px-2 py-0.5 text-[11px] font-bold text-brand-deep tabular-nums">
                      #{rank}
                    </span>
                  </div>
                  <p className="mt-0.5 text-micro font-medium text-text-tertiary">
                    {snapshotSubtitle || "世界排名积分构成"}
                  </p>
                </div>
              </div>

              <div className="flex shrink-0 items-center gap-3">
                <div className="text-right">
                  <div className="text-heading-2 font-bold leading-none text-brand-deep tabular-nums">
                    {totalPoints.toLocaleString()}
                  </div>
                  <div className="mt-0.5 text-[10px] font-medium text-text-tertiary">总积分</div>
                </div>
                <button
                  type="button"
                  onClick={() => onCloseRef.current()}
                  aria-label="关闭积分明细"
                  className="flex h-8 w-8 items-center justify-center rounded-full bg-black/[0.05] text-text-secondary transition-colors hover:bg-black/[0.1] hover:text-text-primary active:scale-95"
                >
                  <X size={18} />
                </button>
              </div>
            </div>

            {/* Scrollable Content */}
            <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain px-4 py-3.5 pb-[max(1.25rem,env(safe-area-inset-bottom))]">
              {isWaiting && showSkeleton && (
                <div className="space-y-3">
                  <div className="rounded-xl border border-brand-deep/10 bg-white p-3.5 space-y-3">
                    {Array.from({ length: 7 }).map((_, idx) => (
                      <div key={idx} className="flex items-center justify-between gap-3">
                        <div className="flex-1 space-y-1.5">
                          <div className="h-4 w-3/4 animate-pulse rounded bg-black/[0.06]" />
                          <div className="h-3 w-1/2 animate-pulse rounded bg-black/[0.05]" />
                        </div>
                        <div className="h-5 w-12 animate-pulse rounded bg-black/[0.06]" />
                      </div>
                    ))}
                  </div>
                </div>
              )}

              {!isWaiting && activeError && (
                <div className="rounded-xl border border-red-200 bg-white p-5 text-center">
                  <p className="text-body font-semibold text-red-700">{activeError}</p>
                  <button
                    type="button"
                    onClick={() => setReloadNonce((n) => n + 1)}
                    className="mt-3 rounded-full bg-brand-deep px-4 py-1.5 text-caption font-bold text-white transition-colors hover:opacity-90 active:scale-95"
                  >
                    重试
                  </button>
                </div>
              )}

              {activeData && activeData.summary.totalEvents === 0 && (
                <div className="rounded-xl border border-border-subtle bg-white p-6 text-center text-body text-text-tertiary">
                  暂无该选手的积分明细数据
                </div>
              )}

              {activeData && activeData.summary.totalEvents > 0 && (
                <div className="space-y-3.5">
                  {/* Counting Events Block */}
                  <section className="overflow-hidden rounded-xl border border-brand-deep/15 bg-white shadow-xs">
                    <div className="flex flex-wrap items-center justify-between gap-2 border-b border-brand-deep/10 bg-brand-mist/35 px-3.5 py-2">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="h-2 w-2 rounded-full bg-brand-deep" />
                        <span className="text-caption font-bold text-brand-deep">
                          有效计分赛事（{activeData.summary.countingCount} 站）
                        </span>
                        {activeData.summary.expiringSoonCount > 0 && (
                          <span className="rounded-full bg-amber-100 px-2 py-0.5 text-[11px] font-semibold text-amber-800">
                            30天内{activeData.summary.expiringSoonCount}站积分到期
                          </span>
                        )}
                      </div>
                      <span className="text-caption font-bold text-brand-deep tabular-nums">
                        合计 {activeData.summary.countingPoints.toLocaleString()} 分
                      </span>
                    </div>

                    <div>
                      {activeData.counting.map((item, idx) => (
                        <BreakdownRow
                          key={item.breakdownId}
                          item={item}
                          index={idx}
                          isCounting={true}
                          onNavigate={onClose}
                        />
                      ))}
                    </div>
                  </section>

                  {/* Non-Counting Events Block */}
                  {activeData.nonCounting.length > 0 && (
                    <section className="overflow-hidden rounded-xl border border-slate-200/90 bg-slate-100/90">
                      <div className="flex items-center gap-2 border-b border-slate-200/80 bg-slate-200/60 px-3.5 py-2">
                        <span className="h-2 w-2 rounded-full bg-slate-400" />
                        <span className="text-caption font-bold text-slate-600">
                          未计入总分赛事（{activeData.nonCounting.length} 站）
                        </span>
                      </div>

                      <div>
                        {activeData.nonCounting.map((item, idx) => (
                          <BreakdownRow
                            key={item.breakdownId}
                            item={item}
                            index={activeData.counting.length + idx}
                            isCounting={false}
                            onNavigate={onClose}
                          />
                        ))}
                      </div>
                    </section>
                  )}
                </div>
              )}
            </div>
          </motion.div>
        </div>
      )}
    </AnimatePresence>,
    document.body,
  );
}
