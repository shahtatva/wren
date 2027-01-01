import type { Metadata } from "next";
import { Suspense } from "react";
import { Talk, TalkFromUrl } from "./talk";

export const metadata: Metadata = {
  title: "Talk with Wren",
};

export default function TalkPage() {
  // The address says which job to practice, and only the browser knows it: the page is prerendered without one.
  return (
    <Suspense fallback={<Talk job={null} />}>
      <TalkFromUrl />
    </Suspense>
  );
}
