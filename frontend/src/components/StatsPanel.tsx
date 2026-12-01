import React, { useState } from 'react'
import type { Stats } from '../hooks/useStats'

export interface ApiUnavailable {
  aircraft: boolean
  railway: boolean
  road: boolean
}

interface Props {
  stats: Stats | null
  unavailable: ApiUnavailable
}

/** Panneau de statistiques en 3 sections repliables (Aérien / Ferré / Routier).
 *  Affiche comptages et niveaux de bruit moyen/max depuis l'endpoint /api/stats.
 *  Si l'API d'un mode de transport est indisponible, ses lignes sont remplacées par un message. */
export default React.memo(function StatsPanel({ stats, unavailable }: Props) {
  const isLoading = stats == null

  return (
    <div className="flex flex-col gap-1.5">
      <Section title="Aérien">
        {unavailable.aircraft ? (
          <SectionMessage text={API_UNAVAILABLE_MESSAGE} />
        ) : stats?.aircraft_sources_unavailable ? (
          <SectionMessage text="Sources de données aériennes indisponibles, en attente de rétablissement" />
        ) : (
          <>
        <StatRow
        label="Avions détectés"
        value={
            isLoading
            ? <span className="animate-pulse text-slate-500">...</span>
            : String(stats?.aircraft_count ?? '-')
        }
        />

        <StatRow
        label="Bruit moyen"
        value={
            isLoading
            ? <span className="animate-pulse text-slate-500">...</span>
            : stats?.aircraft_avg_noise_db != null
                ? `${stats.aircraft_avg_noise_db.toFixed(1)} dB`
                : '-'
        }
        />

        <StatRow
        label="Bruit maximum"
        value={
            isLoading
            ? <span className="animate-pulse text-slate-500">...</span>
            : stats?.aircraft_max_noise_db != null
                ? `${stats.aircraft_max_noise_db.toFixed(1)} dB`
                : '-'
        }
        />
          </>
        )}
      </Section>
      <Section title="Ferré">
        {unavailable.railway ? (
          <SectionMessage text={API_UNAVAILABLE_MESSAGE} />
        ) : (
          <>
        <StatRow
        label="Trains détectés"
        value={
            isLoading
            ? <span className="animate-pulse text-slate-500">...</span>
            : String(stats?.railway_train_count ?? '-')
        }
        />

        <StatRow
        label="Bruit moyen"
        value={
            isLoading
            ? <span className="animate-pulse text-slate-500">...</span>
            : stats?.railway_avg_noise_db != null
                ? `${stats.railway_avg_noise_db.toFixed(1)} dB`
                : '-'
        }
        />

        <StatRow
        label="Bruit maximum"
        value={
            isLoading
            ? <span className="animate-pulse text-slate-500">...</span>
            : stats?.railway_max_noise_db != null
                ? `${stats.railway_max_noise_db.toFixed(1)} dB`
                : '-'
        }
        />
          </>
        )}
      </Section>
      <Section title="Routier">
        {unavailable.road ? (
          <SectionMessage text={API_UNAVAILABLE_MESSAGE} />
        ) : stats?.road_quota_exceeded ? (
          <SectionMessage text="Quota TomTom mensuel gratuit dépassé, données routières non actualisées" />
        ) : (
          <>
            <StatRow
            label="Segments détectés"
            value={
                isLoading
                ? <span className="animate-pulse text-slate-500">...</span>
                : String(stats?.road_segment_count ?? '-')
            }
            />

            <StatRow
            label="Bruit moyen"
            value={
                isLoading
                ? <span className="animate-pulse text-slate-500">...</span>
                : stats?.road_avg_noise_db != null
                    ? `${stats.road_avg_noise_db.toFixed(1)} dB`
                    : '-'
            }
            />

            <StatRow
            label="Bruit maximum"
            value={
                isLoading
                ? <span className="animate-pulse text-slate-500">...</span>
                : stats?.road_max_noise_db != null
                    ? `${stats.road_max_noise_db.toFixed(1)} dB`
                    : '-'
            }
            />
          </>
        )}
      </Section>
    </div>
  )
})

function Section({ title, children }: { title: string; children: React.ReactNode }) {
  const [open, setOpen] = useState(true)
  return (
    <div className="bg-slate-900/95 border border-slate-700 rounded-lg shadow-xl overflow-hidden">
      <button
        onClick={() => setOpen(v => !v)}
        className="w-full flex justify-between items-center px-3 py-1.5 hover:bg-slate-800/60 transition-colors"
      >
        <span className="text-slate-200 text-xs font-semibold tracking-wide uppercase">{title}</span>
        <span className="text-slate-400 text-sm leading-none w-3 text-center">{open ? '−' : '+'}</span>
      </button>
      {open && (
        <div className="px-3 pb-1.5 border-t border-slate-700/50">
          {children}
        </div>
      )}
    </div>
  )
}

const API_UNAVAILABLE_MESSAGE = 'API actuellement indisponible'

/** Message affiché à la place des lignes de stats (même style que les libellés de StatRow). */
function SectionMessage({ text }: { text: string }) {
  return (
    <div className="py-1.5">
      <span className="text-slate-400 text-xs">{text}</span>
    </div>
  )
}

function StatRow({ label, value }: { label: string; value: React.ReactNode }) {
  return (
    <div className="flex justify-between items-center py-1.5 border-b border-slate-700/40 last:border-0">
      <span className="text-slate-400 text-xs">{label}</span>
      <span className="text-sky-400 font-bold text-xs tabular-nums">{value}</span>
    </div>
  )
}
