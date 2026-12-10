# Evaluation results

Run: 2026-12-10 16:33 · mode: voice (TTS->STT->LLM->TTS) · LLM: `gpt-5.4-mini` · STT: `nova-3` (Deepgram)

**Passed: 8/8**

| Avg latency | |
|---|---|
| Speech-to-text | 1934 ms (min 1635, max 2401, n=7) |
| LLM | 1753 ms (min 1360, max 2242, n=8) |
| End of learner speech → first tutor audio | 6289 ms (min 4920, max 7290, n=8) |

Opening line: _Hello, I’m Asha from HR. What job are you applying for?_

| # | Case | Result | Learner | Tutor reply | Check |
|---|---|---|---|---|---|
| 1 | Basic grammar mistake | PASS | Yesterday, I go to the office, and I meet my manager for discuss my project. | That sounds good. What project are you working on? | correction: {'original': 'Yesterday, I go to the office, and I meet my manager for discuss my project.', 'corrected': 'Yesterday, I went to the office, and I met my manager to discuss my project.', 'explanation_hi': 'Past tense में go और meet की जगह went और met आएगा.', 'kind': 'grammar', 'severity': 'major', 'spoken': True, 'policy': 'spoken', 'said': 'Yesterday, I go to the office, and I meet my manager for discuss my project.'} |
| 2 | Vocabulary / word choice | PASS | I did my graduation in commerce, but in my first job, the salary was very less. | Thanks for sharing. Why do you want this new job? | correction: {'original': 'the salary was very less', 'corrected': 'the salary was very low', 'explanation_hi': '“Less” यहाँ सही नहीं है; salary के साथ “low” बोलते हैं।', 'kind': 'vocabulary', 'severity': 'minor', 'spoken': False, 'policy': 'minor - noted, not interrupting', 'said': 'I did my graduation in commerce, but in my first job, the salary was very less.'} |
| 3 | Hindi-English mixed sentence | PASS | मेरा experience customer support में है. मैंने तीन साल काम किया है. | [EN: My experience is in customer support. I worked for three years.] That is good experience. Why do you want this job now? | lang=hindi english_version='My experience is in customer support. I worked for three years.' |
| 4 | Learner doesn't understand the explanation | PASS | Sorry, I did not understand. आप क्या पुछ रहे हो? समझ नहीं आया. | मैं पूछ रही हूँ: आप यह नौकरी क्यों चाहते हैं? आप ऐसे जवाब दे सकते हैं: I want this job because... [EN: Sorry, I did not understand. What are you asking? I did not understand.] I’m asking why you want this job. You can say: I want this job because... | intent=confused hindi_help='मैं पूछ रही हूँ: आप यह नौकरी क्यों चाहते हैं? आप ऐसे जवाब दे सकते हैं: I want this job because...' |
| 5 | Learner changes the topic | PASS | Can we stop the interview now? I want to practice ordering food at a restaurant. | Sure, we can change the topic. Let’s practice ordering food at a restaurant. What would you like to order? | topic is now 'restaurant' |
| 6 | Correct sentence is not corrected out loud | PASS | I would like a vegetable biryani and a sweet lussy, please. | Certainly. One vegetable biryani and one sweet lassi. Would you like anything else? | correction: None |
| 7 | Remembers earlier details | PASS | Before I order, do you remember what work experience I told you about? | Yes, you told me you worked in customer support for three years. Would you like to order anything else? | facts={'education': 'graduation in commerce', 'experience': 'customer support', 'experience_years': '3'} |
| 8 | Learner changes question mid-processing | PASS | What dishes do you recommend here?  ->  (150ms later) Sorry, actually, is the paneer tikka very spicy? | The paneer tikka is mildly spicy. You can ask for less spice. Would you like that? | stale tutor/audio events delivered: 0; engine dropped 0 stale events |

Level trajectory: t1:2(2.38) → t2:2(2.4) → t3:2(1.91) → t4:2(1.94) → t5:2(2.1) → t6:2(2.14) → t7:2(2.19) → t9:2(2.14)
