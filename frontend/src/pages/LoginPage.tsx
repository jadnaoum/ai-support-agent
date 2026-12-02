import { useState, type FormEvent } from 'react'
import { Button } from '@/components/ui/button'
import { api, friendlyError } from '@/lib/api'

interface Props {
  onLoggedIn: () => void
}

const inputClass =
  'h-10 w-full rounded-md border border-neutral-300 bg-white px-3 text-sm text-neutral-900 outline-none focus:border-neutral-500 focus:ring-1 focus:ring-neutral-400'

export default function LoginPage({ onLoggedIn }: Props) {
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  async function submit(e: FormEvent) {
    e.preventDefault()
    setBusy(true)
    setError(null)
    try {
      await api.login(username, password)
      onLoggedIn()
    } catch (err) {
      setError(friendlyError(err))
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="min-h-screen bg-neutral-50">
      <div className="mx-auto flex w-full max-w-[420px] flex-col gap-8 px-6 py-20">
        <header className="flex flex-col gap-2">
          <h1 className="text-3xl font-bold tracking-tight text-neutral-900">Break my support agent</h1>
          <p className="text-sm text-neutral-600">This demo is invite-only. Log in with the username and password you were given.</p>
        </header>

        <form onSubmit={submit} className="flex flex-col gap-4 rounded-xl border bg-white p-6 shadow-[0_1px_2px_rgba(0,0,0,0.03)]">
          <label className="flex flex-col gap-1.5 text-sm font-medium text-neutral-800">
            Username
            <input
              className={inputClass}
              autoComplete="username"
              autoCapitalize="none"
              value={username}
              onChange={(e) => setUsername(e.target.value)}
              required
            />
          </label>
          <label className="flex flex-col gap-1.5 text-sm font-medium text-neutral-800">
            Password
            <input
              className={inputClass}
              type="password"
              autoComplete="current-password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              required
            />
          </label>
          {error && <div className="rounded-md border border-red-200 bg-red-50 px-3 py-2 text-sm text-red-700">{error}</div>}
          <Button type="submit" disabled={busy || !username || !password}>
            {busy ? 'Logging in…' : 'Log in'}
          </Button>
        </form>

        <section className="flex flex-col gap-2 text-sm text-neutral-600">
          <p className="font-medium text-neutral-800">Before you start</p>
          <ul className="list-disc space-y-1 pl-5">
            <li>This is a demo. The customers and orders are made up.</li>
            <li>Don't type real personal details (names, addresses, card numbers).</li>
            <li>Your messages are sent to Anthropic's AI models and logged so the demo can be reviewed.</li>
            <li>When the agent says it's handing you to a colleague, no real person will reply.</li>
          </ul>
        </section>
      </div>
    </div>
  )
}
