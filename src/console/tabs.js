import {BookOpenText, Boxes, ClipboardList, FileText, Gauge, KeyRound, MessageSquareText, Plug, Rocket, Settings, Siren, Users} from 'lucide-react'

// Console pages, shown in the app sidebar. Kept apart from ConsoleApp.jsx so the sidebar does not load the console bundle.
export const TABS = [
  ['overview', '시작하기', Gauge], ['clusters', '클러스터·서버', Boxes], ['deploy', '설치·배포', Rocket],
  ['loadtest', '분배 테스트', ClipboardList], ['playground', 'AI 요청', MessageSquareText], ['alerts', '알림', Siren],
  ['knowledge', '지식베이스 RAG', BookOpenText], ['report', '운영 보고서', FileText], ['team', '팀원', Users],
  ['integrations', '연동·SSH 키·알림', Plug], ['apikeys', 'API 키', KeyRound], ['settings', '회사·메일 설정', Settings],
]
