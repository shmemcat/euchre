import { Navigate, Routes, Route, useLocation } from "react-router-dom";
import { lazy, Suspense, useEffect } from "react";
import { ThemeProvider } from "@/context/ThemeContext";
import { AuthProvider } from "@/context/AuthContext";
import { PreferencesProvider } from "@/context/PreferencesContext";
import { GearOverlay } from "@/components/SettingsGear";
import { TurnSoundProvider } from "@/context/TurnSoundContext";
import { SoundProvider } from "@/context/SoundContext";
import { GameProvider } from "@/context/GameContext";
import Home from "@/pages/Home";
import { MultiplayerProvider } from "@/context/MultiplayerContext";
import { MultiplayerPresence } from "@/components/MultiplayerPresence";
import { AchievementNotifications } from "@/components/AchievementNotifications";

const CreateGame = lazy(() => import("@/pages/CreateGame"));
const GamePage = lazy(() => import("@/pages/GamePage"));
const Rules = lazy(() => import("@/pages/Rules"));
const Options = lazy(() => import("@/pages/Options"));
const Leaderboard = lazy(() => import("@/pages/Leaderboard"));
const Profile = lazy(() => import("@/pages/Profile"));
const User = lazy(() => import("@/pages/User"));
const About = lazy(() => import("@/pages/About"));
const NotFound = lazy(() => import("@/pages/NotFound"));
const Play = lazy(() => import("@/pages/Play"));
const JoinGame = lazy(() => import("@/pages/JoinGame"));
const LobbyPage = lazy(() => import("@/pages/LobbyPage"));
const MultiplayerGame = lazy(() => import("@/pages/MultiplayerGame"));

export default function App() {
   const { pathname } = useLocation();
   useEffect(() => {
      window.scrollTo(0, 0);
   }, [pathname]);
   return (
      <ThemeProvider>
         <AuthProvider>
            <PreferencesProvider>
               <TurnSoundProvider>
                  <SoundProvider>
                     <GameProvider>
                        <MultiplayerProvider>
                           <MultiplayerPresence />
                           <div style={{ position: "relative" }}>
                              <a className="skip-link" href="#page-content">
                                 Skip to content
                              </a>
                              <Suspense fallback={null}>
                                 <Routes>
                                    <Route path="/" element={<Home />} />
                                    <Route path="/play" element={<Play />} />
                                    <Route
                                       path="/game/create"
                                       element={<CreateGame />}
                                    />
                                    <Route
                                       path="/game/join"
                                       element={<JoinGame />}
                                    />
                                    <Route
                                       path="/game/lobby/:code"
                                       element={<LobbyPage />}
                                    />
                                    <Route
                                       path="/game/multi-play/:code"
                                       element={<MultiplayerGame />}
                                    />
                                    <Route
                                       path="/game/single-play"
                                       element={<GamePage />}
                                    />
                                    <Route path="/rules" element={<Rules />} />
                                    <Route path="/options" element={<Options />} />
                                    <Route
                                       path="/stats"
                                       element={
                                          <Navigate to="/leaderboard" replace />
                                       }
                                    />
                                    <Route
                                       path="/leaderboard"
                                       element={<Leaderboard />}
                                    />
                                    <Route path="/profile" element={<Profile />} />
                                    <Route path="/user" element={<User />} />
                                    <Route path="/about" element={<About />} />
                                    <Route path="*" element={<NotFound />} />
                                 </Routes>
                              </Suspense>
                              <GearOverlay />
                              <AchievementNotifications />
                           </div>
                        </MultiplayerProvider>
                     </GameProvider>
                  </SoundProvider>
               </TurnSoundProvider>
            </PreferencesProvider>
         </AuthProvider>
      </ThemeProvider>
   );
}
