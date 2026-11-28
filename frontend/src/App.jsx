import { lazy, Suspense, useEffect } from 'react'
import { AuthProvider, useAuth } from './hooks/useAuth'
import { useTheme } from './hooks/useTheme'
import { ToastProvider, useToast } from './components/Toast'
import LoginPage from './components/LoginPage'
import Splash from './components/Splash'

const ChatPage = lazy(() => import('./components/ChatPage'))

function Shell() {
  const { user, booting } = useAuth()
  const { theme, toggleTheme } = useTheme()
  const toast = useToast()

  useEffect(() => {
    const handler = () => {
      toast('应用已更新，刷新页面即可使用新版本', 'info')
    }
    window.addEventListener('dc:sw-updated', handler)
    return () => window.removeEventListener('dc:sw-updated', handler)
  }, [toast])

  if (booting && !user) return <Splash />
  if (!user) return <LoginPage theme={theme} onToggleTheme={toggleTheme} />
  return (
    <Suspense fallback={<Splash />}>
      <ChatPage theme={theme} onToggleTheme={toggleTheme} />
    </Suspense>
  )
}

export default function App() {
  return (
    <ToastProvider>
      <AuthProvider>
        <Shell />
      </AuthProvider>
    </ToastProvider>
  )
}
