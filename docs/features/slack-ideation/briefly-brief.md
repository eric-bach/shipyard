title: Add follow-up chat to single-video summaries, with automatic video check
problem: The user (currently just the app's owner) summarizes a YouTube video on the summarize page and often wants more: the exact moment something happened, or deeper analysis where the summary was too generic or brief. Today the summary is a dead end. The only options are to search the transcript, rewatch the video, or edit the Additional Instructions and regenerate the whole summary. The brevity is partly by design, because the summary prompt limits each section to 3-5 sentences. Some questions are also visual, for example "show me the scene where bluff rolled a 7 back to back in bubble craps", and the transcript alone may not answer them.
direction: Add a follow-up chat to the single-video summary on the summarize page. Each question is answered first from the video's transcript and summary. If they cannot settle the question, the system automatically checks the video itself and answers from that, with no extra click. If an answer is poor, the user sends another message, which can explicitly ask for the video to be checked. Answers include clickable timestamps that open YouTube at that moment, as summary timestamps already do. "Show me" means a link to the moment, not an embedded clip.

Why this approach: longer summaries alone would be simpler but cannot answer specific questions. Transcript-only chat is cheap but misses things shown and not said. Using the full video for every question would be slower and costlier. A manual "Check the video" button was considered for cost control, but the user preferred automatic.

Before building the rest, test the video check on a few real videos, including the bubble craps example, because this is the riskiest part.

Relevant existing pieces:

- frontend/app/(main)/summarize/page.tsx shows the summary and links its timestamps.
- frontend/app/api/summarize/route.ts calls the agent and sends the one-time summary email when a summary finishes. Chat answers must not trigger that email. It also builds the agent session ID from the video ID alone, so the session is shared by everyone who summarizes that video. Chat must not rely on it to keep conversations separate.
- backend/agent/src/agent.py is stateless and only summarizes, so Q&A is a new capability.
- backend/agent/tools/youtube_transcript.py already caches transcripts per video in S3.
- backend/agent/tools/youtube_gemini.py calls Gemini, using gemini-3.5-flash-lite by default. Google lists that model as supporting a mode that inspects only the relevant parts of a video.
  success_criteria:
  - After a single-video summary finishes, the user can ask follow-up questions on the same page without regenerating the summary.
  - For "when did X happen?" questions, the answer includes a clickable timestamp that opens YouTube at the right moment, checked by hand on real videos.
  - For requests to go deeper on part of a summary, the answer adds specifics from the video that the summary left out.
  - When the transcript and summary cannot settle a question, the system checks the video automatically, without the user asking.
  - The bubble craps example, asked about a video where it happens, returns a timestamp at the back-to-back 7s.
  - If neither the transcript nor the video supports an answer, the chat says so instead of inventing a moment or timestamp.
  - A follow-up message can refer to earlier messages in the same conversation, and can explicitly ask for the video to be checked.
  - Chat works when the summarize page is opened from a subscription email link.
  - Chat messages never trigger an email, and subscription processing and email content are unchanged.
  - One user's conversation is never visible to, or used in answers for, another user.
    assumptions:
  - Gemini can reliably find specific visual events, such as consecutive dice rolls. This is unproven and is the riskiest assumption.
  - The system can usually tell when the transcript is not enough. When it wrongly thinks it is, the user will send another message.
  - Google's selective video mode will work for this app. Google's launch post says it supports YouTube videos and 3.5 Flash-Lite, but the developer docs show it only with uploaded files and through the Interactions API, while the app currently uses generateContent.
  - The selective mode keeps video checks affordable. The savings of up to 88% fewer tokens are Google's own figures. Without it, the documented rate of about 100 tokens per second means roughly 360,000 tokens for an hour of video.
  - Slower and costlier answers are acceptable when the video is checked, since the user chose automatic after hearing that trade-off.
  - Google's YouTube URL input stays available. It is in preview, works only with public videos, and its pricing and limits may change.
  - When a video has no transcript, questions go straight to the video check.
    not_doing:
  - Chat for subscription batch summaries or inside their emails: those run in the background and are not interactive.
  - Saving conversations after a refresh or later visit: the user does not need it, and it would be a larger feature.
  - Questions across several videos: the need is about the one video being viewed.
  - Embedded or extracted video clips: a timestamp link already takes the user to the moment.
  - A manual "Check the video" button: the user chose automatic checking and can ask again in chat.
  - A longer or "detailed" summary option: chat covers the need for depth on demand, so this can be considered separately.
    open_questions:
  - How accurate must the early video test be to go ahead, and what should happen if it falls short: ship transcript-only chat first, or try a stronger model?
  - Should there be a limit on video checks or video length to cap cost? None was agreed. It matters more if others start using the app, because self sign-up is enabled.
    sources:
  - https://aistudio.google.com/docs/video-understanding
  - https://blog.google/innovation-and-ai/models-and-research/gemini-models/introducing-agentic-video-in-gemini/

[22s, $0.83 so far at list price]
