import { Routes, Route } from "react-router-dom";
import Layout from "./components/Layout";
import Dashboard from "./pages/Dashboard";
import Sources from "./pages/Sources";
import Drafts from "./pages/Drafts";
import Archive from "./pages/Archive";
import Settings from "./pages/Settings";
import Evolution from "./pages/Evolution";
import DraftEdit from "./pages/DraftEdit";
import SearchCreate from "./pages/SearchCreate";
import SeriesCreate from "./pages/SeriesCreate";
import SeriesLibrary from "./pages/SeriesLibrary";
import Placeholder from "./pages/Placeholder";

export default function App() {
  return (
    <Routes>
      <Route element={<Layout />}>
        <Route path="/" element={<Dashboard />} />
        <Route path="/archive" element={<Archive />} />
        <Route path="/drafts" element={<Drafts />} />
        <Route path="/drafts/:id/edit" element={<DraftEdit />} />
        <Route path="/search-create" element={<SearchCreate />} />
        <Route path="/series-create" element={<SeriesCreate />} />
        <Route path="/series" element={<SeriesLibrary />} />
        <Route path="/sources" element={<Sources />} />
        <Route path="/settings" element={<Settings />} />
        <Route path="/evolution" element={<Evolution />} />
        <Route path="*" element={<Placeholder title="未找到页面" />} />
      </Route>
    </Routes>
  );
}
