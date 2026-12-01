import React, { useEffect, useState } from 'react'
import { Activity, Boxes, Clock3, Database, GitBranch, LayoutDashboard, Menu, Server, Terminal } from 'lucide-react'
import ActualDashboard from './ActualDashboard.jsx'
import RoutingAnalysis from './RoutingAnalysis.jsx'

const ConsoleApp = React.lazy(() => import('./console/ConsoleApp.jsx'))

// Sidebar links point at sections of the real-server dashboard.
const SECTIONS = [
  [LayoutDashboard, '대시보드', '#overview', 'overview'],
  [Activity, '실시간 요청 흐름', '#live-flow', 'actual-flow'],
  [Server, 'GPU 서버 상태', '#servers', 'actual-servers'],
  [Database, 'GPU 자원 현황', '#factors', 'actual-factors'],
  [GitBranch, '서버 선택 근거', '#routing', 'actual-routing'],
  [Terminal, '최근 분배 기록', '#request-logs', 'actual-request-logs'],
  [Clock3, '실제 요청 결과', '#completions', 'actual-completions'],
]
const sectionTarget = Object.fromEntries(SECTIONS.map(([, , href, id]) => [href, id]))

const currentHash = () => window.location.hash || '#overview'
const pageFor = hash => hash === '#analysis' ? 'analysis' : hash.startsWith('#console') ? 'console' : 'dashboard'

export default function App() {
  const [hash, setHash] = useState(currentHash)
  const [menu, setMenu] = useState(false)
  const page = pageFor(hash)
  useEffect(() => {
    const update = () => setHash(currentHash())
    window.addEventListener('hashchange', update)
    return () => window.removeEventListener('hashchange', update)
  }, [])
  useEffect(() => {
    if (page !== 'dashboard') return
    // The dashboard mounts asynchronously; wait a frame so the section exists.
    const frame = requestAnimationFrame(() => document.getElementById(sectionTarget[hash] || 'overview')?.scrollIntoView({block: 'start'}))
    return () => cancelAnimationFrame(frame)
  }, [hash, page])
  const link = (href, label, Icon, current) => <a href={href} key={href} className={current ? 'active' : ''}
    aria-current={current ? 'location' : undefined} onClick={() => setMenu(false)}><Icon size={18}/>{label}</a>
  return <div className={`app-shell integrated-dashboard ${menu ? 'menu-open' : ''}`}>
    <aside>
      <nav aria-label="대시보드 메뉴"><p>WORKSPACE</p>
        {SECTIONS.map(([Icon, label, href]) => link(href, label, Icon, page === 'dashboard' && hash === href))}
      </nav>
      <nav className="analysis-nav" aria-label="분석 메뉴">
        {link('#analysis', '상세 분석', Activity, page === 'analysis')}
        {link('#console/overview', '솔루션 콘솔', Boxes, page === 'console')}
      </nav>
    </aside>
    <main className="simulation-app" id="overview"><header>
      <button className="mobile-menu" aria-label="메뉴 열기" aria-expanded={menu} onClick={() => setMenu(x => !x)}><Menu/></button>
      <div className="title"><h1>로드밸런서 대시보드</h1></div>
    </header>
      {page === 'dashboard' && <div className="content"><ActualDashboard/></div>}
      {page === 'analysis' && <div className="content"><RoutingAnalysis/></div>}
      {page === 'console' && <div className="content"><React.Suspense fallback={<p>콘솔을 불러오는 중입니다…</p>}><ConsoleApp/></React.Suspense></div>}
    </main>
  </div>
}
