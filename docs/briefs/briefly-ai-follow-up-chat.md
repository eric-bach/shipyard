# Add follow-up chat about the video to the Summarize page

- **Issue Type:** Feature
- **Priority:** Medium
- **Component:** Summarize page
- **Labels:** follow-up-chat, video-summary, gemini, frontend, agent

## Background & Problem Statement

Briefly AI's Summarize page (frontend/app/(main)/summarize/page.tsx) streams an AI summary of a YouTube video and offers a Full Transcript tab. The summary is a dead end: a user who wants more detail, a clarification, or the moment something was said or happened has to watch the video or search the transcript. The first user is the product owner, with other signed-in users possible later.

Questions can be about what is shown as well as what is said. The motivating example is asking when "bluff rolls 2 7s back to back in craps", which may never be spoken aloud.

The chosen approach is to send Gemini the video with each question, together with the cached transcript when there is one. Summaries already work this way: backend/agent/tools/youtube_gemini.py passes the YouTube link as a video part and adds the transcript to the prompt. This is the simplest option that covers on-screen content.

Two cheaper alternatives were turned down. Answering from the transcript first and using the video only when needed can miss on-screen moments without knowing it. Building a detailed visual log once and answering from that cannot answer anything the log missed.

Low cost matters more than speed. The estimated input cost is about 3-4 cents per question for a 20-minute video and 11 cents for a one-hour video, before output, transcript and any caching discount. This is based on about 100 tokens per second of video (https://aistudio.google.com/docs/video-understanding) and $0.30 per 1M input tokens for Gemini 3.5 Flash-Lite (https://aistudio.google.com/docs/pricing), the default model in the repo.

The existing summary, transcript, prompt override and email behaviour deliberately stays the same.

## Objective

Add a chat below a finished video summary on the Summarize page, so a signed-in user can ask follow-up questions and get answers based only on that video, covering both what is said and what is shown, with clickable timestamps. Chats last only while the page is open. Existing summaries, transcripts, subscription processing and emails must keep working as they do today.

## In Scope

1. Chat on the Summarize page

- Show a chat below the summary once a video summary has finished successfully. Do not offer it while the summary is loading, or when the result is an error or a notice such as the ones for Shorts and live streams.
- Let the user ask several questions in a row, with later questions able to refer to earlier questions and answers in the same chat.
- Make timestamps in answers clickable links to that moment in the YouTube video, as they are in summaries today.
- Show that an answer is in progress. If a question fails, show a clear error and let the user try again without losing the summary or earlier messages.
- Clear the chat when the page is closed or reloaded, or when a different video is summarized. Do not save it anywhere for later viewing.

2. Answering questions

- Give Gemini the video itself with every question, plus the cached transcript when available, so answers can cover on-screen content.
- Still answer from the video when no transcript is available.
- Answer only from the video, without general knowledge or web search, and say so when the video does not cover the question.
- For questions about when something was said or happened, give the timestamp or timestamps.
- When something cannot be seen or heard clearly, give the best match with a timestamp and clearly mark it as uncertain. Do not present it as fact.
- Keep the summary flow separate: asking a question must not regenerate the summary, overwrite the summary cache or send an email.

3. Access and cost

- Require a signed-in user for chat requests, as the existing summarize API does.
- Keep the cost per question low. Where practical, structure requests so Gemini's automatic caching can reuse the video and transcript across questions, for example by keeping shared content first and unchanged (https://aistudio.google.com/docs/caching).

4. Tests

- Add automated tests for answering a question, a missing transcript, a failed request, unauthenticated access, and the existing summary request still working.
- Check answer quality by hand on at least one real video with a spoken-detail question, a find-the-moment question, an on-screen-only question such as the craps example, and a question the video does not cover.

## Out of Scope

- Changes to subscription or ad hoc emails, including a new chat link: left out to keep this focused. The existing email link already opens the Summarize page, where chat will be available.
- Fixing the duplicate email that can be sent when a user with one-time notifications enabled opens an email link: an existing issue tied to the email flow, left for separate work.
- Saved chats or chat history: the user is happy for chats to disappear, and saving them would add storage, history screens and deletion.
- Web search or general-knowledge answers: answers should stick to the video.
- Usage tracking: not wanted for now.
- Chat for YouTube Shorts and live streams: the app does not summarize these today.
- Transcript-first answering: cheaper, but can miss on-screen moments without knowing it.
- A pre-built visual log of each video: cannot answer questions about details the log missed.

## Dependencies & Prerequisites

- The existing Google API key and Gemini access used by the agent.
- Gemini's support for YouTube links, which is in preview and works only with public videos (https://aistudio.google.com/docs/video-understanding).
- The existing AgentCore agent runtime, S3 transcript cache and Cognito sign-in.
- The video_processor Lambda calls the same agent as the Summarize page, so its current request and response format must keep working.

## Success Criteria

- [ ] After a video summary finishes, a signed-in user can ask a question below it and get an answer about that video.
- [ ] A follow-up question that refers to an earlier answer in the same chat is understood correctly.
- [ ] A question about when something was said returns a timestamp that opens the video at the right moment.
- [ ] A question about something only shown on screen is answered using the video, even when the transcript does not mention it.
- [ ] An unclear on-screen moment returns a best match with a timestamp, clearly marked as uncertain.
- [ ] A question the video does not cover gets a reply saying so, not an invented or general-knowledge answer.
- [ ] Chat still works for a public video with no available transcript.
- [ ] A failed question shows an error and can be retried, with the summary and earlier messages still visible.
- [ ] Chat is not offered for Shorts, live streams, failed summaries or summaries still loading.
- [ ] Reloading the page or summarizing another video clears the chat.
- [ ] Unauthenticated chat requests are rejected.
- [ ] Asking questions sends no email and does not regenerate or change the cached summary.
- [ ] Existing summaries, the transcript tab, prompt overrides, subscription processing and emails work as before.
- [ ] The automated tests listed in scope pass, and the manual answer-quality check has been completed with its results recorded.
- [ ] The product owner judges that follow-up answers are useful without having to open the video.

## Assumptions & Open Questions

- Assumption: Gemini can find fast on-screen events well enough to be useful. It samples one frame per second by default, and Google warns that fast action can lose detail (https://aistudio.google.com/docs/video-understanding). Reading dice and counting back-to-back rolls has not been tested. Try the craps question on a real video in AI Studio before building.
- Assumption: about 3-11 cents of video input per question for 20-60 minute videos is acceptable. This is an estimate, not a measured cost, and transcript, chat history and output add to it.
- Assumption: automatic caching may cut the cost of repeated input by up to 90%, but it is not guaranteed (https://aistudio.google.com/docs/caching). Whether it applies to YouTube links is unconfirmed, so the feature must not depend on it.
- Open question: what happens with very long videos? Google says models with a 1M-token context can process up to about 3 hours at the default resolution (https://aistudio.google.com/docs/video-understanding). Transcript and chat history also use that space. Spec should set a limit and a clear message.
- Open question: should there be a limit on question length or on questions per chat? None was agreed. Spec should consider one before the app is opened to more users.
- Open question: should chat follow the user's Additional Instructions, such as "don't spoil the ending"? This was not discussed. A sensible default is to follow them unless the question directly asks for the withheld detail.
- Assumption: YouTube link support will stay available on workable terms. It is in preview, so its pricing and limits may change.

[25s, $0.86 so far at list price]
