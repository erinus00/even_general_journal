// 일반 저널 감염 논문 — Even Realities G2 (Even Hub) plugin.
// Journals: Lancet, NEJM, JAMA, BMJ, JAMA Internal Medicine,
// Annals of Internal Medicine, JKMS — infection articles only.
//
// Shows one article at a time on the 576x288 glasses canvas:
// journal + date + position, Korean title, and a short structured Korean
// summary in three items: 목적 (purpose) / 연구 형태 (design) / 결과 (result).
//   tap / scroll down  -> next article (in detail view: next detail page,
//                         then next article after the last page)
//   scroll up          -> previous article (in detail view: previous
//                         detail page, then previous article)
//   long press         -> toggle the detailed Korean summary (목적/방법/
//                         결과/의의, bundled detailKo) for the current
//                         article, shown directly on the glasses; entering
//                         detail view also records a ★ request in the queue
//   double tap         -> exit (system confirmation dialog)
//
// Detail requests are persisted in the phone webview's localStorage
// (key below) as a queue of {pmid, title, journal, requestedAt, status}.
// Each new request is also POSTed as JSON text to a private ntfy.sh
// topic; Muse polls that topic periodically and delivers detailed
// Korean summaries of starred articles in chat. Failures leave the
// item queued locally. In the webview console, `exportDetailRequests()`
// returns the queue as a JSON string for manual handoff.
//
// Data: on startup the app fetches the latest articles.json from
// GitHub Pages (updated daily by Muse's cron), falling back to the
// bundled src/data/articles.json if the fetch fails or times out.
// That needs the "network" permission whitelist in app.json to include
// https://erinus00.github.io.

import {
  waitForEvenAppBridge,
  TextContainerProperty,
  TextContainerUpgrade,
  CreateStartUpPageContainer,
  OsEventTypeList,
} from '@evenrealities/even_hub_sdk'
import data from './data/articles.json'

interface Article {
  pmid: string
  journal: string
  pubDate: string
  titleEn: string
  titleKo: string
  summaryKo: {
    purpose: string
    design: string
    result: string
  }
  detailKo: string
  url: string
  doi: string
}

interface DetailRequest {
  pmid: string
  title: string
  journal: string
  requestedAt: string
  status: 'queued' | 'sent'
}

// ntfy.sh topic Muse polls for detail requests. The topic name is in
// the public bundle by necessity; payloads carry only PMID/title/journal.
const DETAIL_REQUEST_ENDPOINT = 'https://ntfy.envs.net/even-journal-1bc7edcc6dd0f53839344f88'
const STORAGE_KEY = 'even-journal-detail-requests-v1'
// Latest article data, refreshed daily on GitHub Pages. The date query
// busts the Pages/CDN cache so a same-day update shows up on relaunch.
const LATEST_DATA_URL = 'https://erinus00.github.io/even_general_journal/articles.json'

const bundledArticles = data.articles as Article[]

function isArticleArray(value: unknown): value is Article[] {
  return (
    Array.isArray(value) &&
    value.length > 0 &&
    value.every(
      (a) =>
        a !== null &&
        typeof a === 'object' &&
        typeof (a as Article).pmid === 'string' &&
        typeof (a as Article).titleKo === 'string' &&
        typeof (a as Article).detailKo === 'string' &&
        typeof (a as Article).summaryKo?.purpose === 'string' &&
        typeof (a as Article).summaryKo?.design === 'string' &&
        typeof (a as Article).summaryKo?.result === 'string',
    )
  )
}

async function loadLatestArticles(): Promise<Article[]> {
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), 4000)
  try {
    const today = new Date().toISOString().slice(0, 10)
    const res = await fetch(`${LATEST_DATA_URL}?t=${today}`, {
      signal: controller.signal,
      cache: 'no-store',
    })
    if (!res.ok) return bundledArticles
    const json: unknown = await res.json()
    const list = (json as { articles?: unknown })?.articles
    return isArticleArray(list) ? list : bundledArticles
  } catch {
    return bundledArticles // offline / timeout / bad payload: bundled data
  } finally {
    clearTimeout(timer)
  }
}

// Render bundled data immediately; swap in the fetched latest data
// once it arrives (see below, after the startup page is created).
let articles = bundledArticles
let index = 0
let detailMode = false
let detailPage = 0
let notice = ''
let noticeTimer: ReturnType<typeof setTimeout> | undefined
// A long press may be followed by a CLICK on release; swallow that click
// so requesting a summary does not also advance to the next article.
let suppressClickUntil = 0

function loadRequests(): DetailRequest[] {
  try {
    const raw = localStorage.getItem(STORAGE_KEY)
    const parsed: unknown = raw ? JSON.parse(raw) : []
    return Array.isArray(parsed) ? (parsed as DetailRequest[]) : []
  } catch {
    return []
  }
}

function saveRequests(requests: DetailRequest[]): void {
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(requests))
  } catch {
    // Storage unavailable (private mode etc.): keep working in-memory only.
  }
}

let requests = loadRequests()

function isRequested(pmid: string): boolean {
  return requests.some((r) => r.pmid === pmid)
}

async function postToEndpoint(payload: Record<string, unknown>): Promise<boolean> {
  if (!DETAIL_REQUEST_ENDPOINT) return false
  try {
    // ntfy.sh accepts a plain-text body; send JSON as text so the
    // request stays a CORS-simple request (no preflight).
    const res = await fetch(DETAIL_REQUEST_ENDPOINT, {
      method: 'POST',
      body: JSON.stringify(payload),
      keepalive: true,
    })
    return res.ok
  } catch {
    return false // offline etc.: item stays queued locally
  }
}

async function toggleDetailRequest(article: Article): Promise<void> {
  // Long press toggles the on-glasses detailed summary. The queue below
  // is secondary bookkeeping (★) for a future Muse handoff.
  detailMode = !detailMode
  detailPage = 0
  refresh()
  if (!detailMode || isRequested(article.pmid)) return
  const request: DetailRequest = {
    pmid: article.pmid,
    title: article.titleEn,
    journal: article.journal,
    requestedAt: new Date().toISOString(),
    status: 'queued',
  }
  requests = [...requests, request]
  saveRequests(requests)
  const sent = await postToEndpoint({ action: 'request', ...request })
  if (sent) {
    requests = requests.map((r) =>
      r.pmid === request.pmid ? { ...r, status: 'sent' as const } : r,
    )
    saveRequests(requests)
  }
}

// Resend any locally queued requests that never reached ntfy.
void (async () => {
  for (const r of requests.filter((x) => x.status === 'queued')) {
    if (await postToEndpoint({ action: 'request', ...r })) {
      requests = requests.map((x) =>
        x.pmid === r.pmid ? { ...x, status: 'sent' as const } : x,
      )
      saveRequests(requests)
    }
  }
})()

// Manual queue export for the prototype (webview console / future bridge).
;(window as unknown as Record<string, unknown>).exportDetailRequests = () =>
  JSON.stringify(requests, null, 2)

function detailPages(a: Article): string[] {
  const paras = a.detailKo.split('\n').filter(Boolean)
  const pages: string[] = []
  let cur = ''
  for (const para of paras) {
    if (cur && (cur + '\n' + para).length > 230) {
      pages.push(cur)
      cur = para
    } else {
      cur = cur ? cur + '\n' + para : para
    }
  }
  if (cur) pages.push(cur)
  return pages.length ? pages : ['상세 요약이 없습니다.']
}

function render(i: number): string {
  if (articles.length === 0) {
    return '새 논문이 없습니다.\n\n더블 탭: 종료'
  }
  const a = articles[i]
  if (detailMode) {
    const pages = detailPages(a)
    detailPage = Math.min(detailPage, pages.length - 1)
    return [
      `[상세] ${a.journal}  (${i + 1}/${articles.length}) · ${detailPage + 1}/${pages.length}쪽`,
      a.titleKo,
      pages[detailPage],
      '탭/아래: 다음 쪽 · 위: 이전 쪽 · 길게: 짧은 요약으로',
    ].join('\n')
  }
  const lines = [
    `[${a.journal}] ${a.pubDate}  (${i + 1}/${articles.length})` +
      (requests.length > 0 ? `  · ★ ${requests.length}편` : ''),
    '',
    a.titleKo,
    `목적: ${a.summaryKo.purpose}`,
    `형태: ${a.summaryKo.design}`,
    `결과: ${a.summaryKo.result}`,
  ]
  if (notice) {
    lines.push(notice)
  } else if (isRequested(a.pmid)) {
    lines.push('★ 길게 누르기: 자세히 정리 보기')
  } else {
    lines.push('길게 누르기: 자세히 정리해 주세요')
  }
  lines.push('탭/아래: 다음 · 위: 이전 · 더블 탭: 종료')
  return lines.join('\n')
}

const bridge = await waitForEvenAppBridge()

function refresh(): void {
  bridge.textContainerUpgrade(
    new TextContainerUpgrade({
      containerID: 1,
      containerName: 'main',
      content: render(index),
    }),
  )
}

function showNotice(text: string): void {
  notice = text
  refresh()
  clearTimeout(noticeTimer)
  noticeTimer = setTimeout(() => {
    notice = ''
    refresh()
  }, 2500)
}

const mainText = new TextContainerProperty({
  xPosition: 0,
  yPosition: 0,
  width: 576,
  height: 288,
  borderWidth: 0,
  borderColor: 5,
  paddingLength: 8,
  containerID: 1,
  containerName: 'main',
  content: render(index),
  isEventCapture: 1,
})

const result = await bridge.createStartUpPageContainer(
  new CreateStartUpPageContainer({
    containerTotalNum: 1,
    textObject: [mainText],
  }),
)

if (result !== 0) {
  console.error('createStartUpPageContainer failed:', result)
}

// Swap in today's data from GitHub Pages when it arrives; on any
// failure loadLatestArticles returns the bundled list, so this is a
// no-op offline. Keep the current position, clamped to the new list.
void loadLatestArticles().then((latest) => {
  if (latest === bundledArticles) return
  articles = latest
  index = Math.min(index, articles.length - 1)
  detailMode = false
  detailPage = 0
  refresh()
})

function show(i: number): void {
  if (articles.length === 0) return
  index = (i + articles.length) % articles.length
  detailMode = false
  detailPage = 0
  notice = ''
  clearTimeout(noticeTimer)
  refresh()
}

bridge.onEvenHubEvent((event) => {
  // Taps and long presses arrive on sysEvent; scroll-boundary events
  // arrive on textEvent. Hosts may omit the protobuf zero value for
  // CLICK_EVENT. SDK 0.0.16 OsEventTypeList includes LONG_PRESS_EVENT (9)
  // and LONG_PRESS_RELEASE_EVENT (10).
  const sysType = event.sysEvent
    ? event.sysEvent.eventType ?? OsEventTypeList.CLICK_EVENT
    : undefined
  const textType = event.textEvent?.eventType

  if (sysType === OsEventTypeList.DOUBLE_CLICK_EVENT) {
    // Mode 1 shows the system exit-confirmation dialog (required on root page).
    bridge.shutDownPageContainer(1)
    return
  }
  if (sysType === OsEventTypeList.LONG_PRESS_EVENT) {
    suppressClickUntil = Date.now() + 1000
    if (articles.length > 0) void toggleDetailRequest(articles[index])
    return
  }
  if (sysType === OsEventTypeList.LONG_PRESS_RELEASE_EVENT) {
    suppressClickUntil = Date.now() + 500
    return
  }
  if (
    sysType === OsEventTypeList.CLICK_EVENT ||
    textType === OsEventTypeList.SCROLL_BOTTOM_EVENT
  ) {
    if (sysType === OsEventTypeList.CLICK_EVENT && Date.now() < suppressClickUntil) {
      return
    }
    if (detailMode && detailPage < detailPages(articles[index]).length - 1) {
      detailPage += 1
      refresh()
    } else {
      show(index + 1)
    }
  } else if (textType === OsEventTypeList.SCROLL_TOP_EVENT) {
    if (detailMode && detailPage > 0) {
      detailPage -= 1
      refresh()
    } else {
      show(index - 1)
    }
  }
})
