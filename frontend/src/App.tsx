import { useCallback, useEffect, useState } from 'react'
import { Navigate, Route, Routes } from 'react-router-dom'
import SetupPage from '@/pages/SetupPage'
import ChatPage from '@/pages/ChatPage'
import LoginPage from '@/pages/LoginPage'
import { api, LOGIN_REQUIRED_EVENT, type Me } from '@/lib/api'

type AuthState = { kind: 'checking' } | { kind: 'login' } | { kind: 'in'; me: Me } | { kind: 'offline' }

export default function App() {
  const [auth, setAuth] = useState<AuthState>({ kind: 'checking' })

  const check = useCallback(() => {
    api
      .me()
      .then((me) => setAuth({ kind: 'in', me }))
      .catch((e) => setAuth(e?.status === 401 ? { kind: 'login' } : { kind: 'offline' }))
  }, [])

  useEffect(() => {
    check()
    const onRequired = () => setAuth({ kind: 'login' })
    window.addEventListener(LOGIN_REQUIRED_EVENT, onRequired)
    return () => window.removeEventListener(LOGIN_REQUIRED_EVENT, onRequired)
  }, [check])

  if (auth.kind === 'checking') return null
  if (auth.kind === 'login') return <LoginPage onLoggedIn={check} />

  const tester = auth.kind === 'in' ? auth.me.tester : null
  const logout = () => api.logout().finally(() => setAuth({ kind: 'login' }))

  return (
    <>
      {tester && (
        <div className="fixed bottom-3 right-4 z-50 flex items-center gap-3 rounded-full border bg-white/90 px-3 py-1 text-xs text-neutral-600 shadow-sm backdrop-blur">
          <span>
            Logged in as <span className="font-medium text-neutral-900">{tester.username}</span>
          </span>
          <button type="button" onClick={logout} className="font-medium text-neutral-900 hover:underline">
            Log out
          </button>
        </div>
      )}
      <Routes>
        <Route path="/" element={<SetupPage />} />
        <Route path="/chat/:conversationId" element={<ChatPage />} />
        <Route path="/replay/:conversationId" element={<ChatPage readOnly />} />
        <Route path="*" element={<Navigate to="/" replace />} />
      </Routes>
    </>
  )
}
