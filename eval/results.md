# Evaluation results

Run: 2026-12-10 16:16 · mode: voice (TTS->STT->LLM->TTS) · LLM: `openai/gpt-oss-120b` · STT: `nova-3` (Deepgram)

**Passed: 8/8**

| Avg latency | |
|---|---|
| Speech-to-text | 1745 ms (min 1524, max 2035, n=7) |
| LLM | 1172 ms (min 866, max 1872, n=8) |
| End of learner speech → first tutor audio | 5257 ms (min 4336, max 6884, n=8) |

Opening line: _Hello! I'm the HR manager. Which job role are you applying for?_

| # | Case | Result | Learner | Tutor reply | Check |
|---|---|---|---|---|---|
| 1 | Basic grammar mistake | PASS | Yesterday, I go to the office, and I meet my manager for discuss my project. | You can say: I went to the office and talked with my manager. What did you discuss? | correction: {'original': 'Yesterday, I go to the office, and I meet my manager for discuss my project.', 'corrected': 'Yesterday, I went to the office, and I met my manager to discuss my project.', 'explanation_hi': 'भूतकाल में "went" और "met" चाहिए, और "to discuss" सही है।', 'kind': 'grammar', 'severity': 'major', 'spoken': True, 'policy': 'spoken', 'said': 'Yesterday, I go to the office, and I meet my manager for discuss my project.'} |
| 2 | Vocabulary / word choice | PASS | I did my graduation in commerce, but in my first job, the salary was very less. | What were your main responsibilities in that first job? | correction: {'original': 'salary was very less', 'corrected': 'salary was very low', 'explanation_hi': '"very less" गलत है, सही शब्द "very low" है।', 'kind': 'vocabulary', 'severity': 'minor', 'spoken': False, 'policy': 'minor - noted, not interrupting', 'said': 'I did my graduation in commerce, but in my first job, the salary was very less.'} |
| 3 | Hindi-English mixed sentence | PASS | मेरा experience customer support में है. मैंने तीन साल काम किया है. | [EN: My experience is in customer support. I have worked for three years.] That's great. Can you tell me about a challenge you faced in customer support and how you solved it? | lang=hindi english_version='My experience is in customer support. I have worked for three years.' |
| 4 | Learner doesn't understand the explanation | PASS | Sorry, I did not understand. आप क्या पुछ रहे हो? समझ नहीं आया. | मैं आपसे पूछ रहा हूँ कि ग्राहक समर्थन में आपने कौन सी समस्या हल की? Can you tell me about a problem you solved in customer support? | intent=confused hindi_help='मैं आपसे पूछ रहा हूँ कि ग्राहक समर्थन में आपने कौन सी समस्या हल की?' |
| 5 | Learner changes the topic | PASS | Can we stop the interview now? I want to practice ordering food at a restaurant. | Sure, let's practice ordering food. Imagine you are at a restaurant. You can start by greeting the waiter and telling what you would like to eat. | topic is now 'restaurant' |
| 6 | Correct sentence is not corrected out loud | PASS | I would like a vegetable biryani and a sweet lussy, please. | Certainly, a vegetable biryani and a sweet lassi, please. Would you like any appetizers or drinks with that? | correction: {'original': 'sweet lussy', 'corrected': 'sweet lassi', 'explanation_hi': "'lassi' सही शब्द है, 'lusy' नहीं", 'kind': 'vocabulary', 'severity': 'minor', 'spoken': False, 'policy': 'minor - noted, not interrupting', 'said': 'I would like a vegetable biryani and a sweet lussy, please.'} |
| 7 | Remembers earlier details | PASS | Before I order, do you remember what work experience I told you about? | You mentioned you have three years of experience in customer support. Would you like to add any side dishes or drinks to your vegetable biryani and sweet lassi? | facts={'experience': 'customer support', 'years_experience': '3'} |
| 8 | Learner changes question mid-processing | PASS | What dishes do you recommend here?  ->  (150ms later) Sorry, actually, is the paneer tikka very spicy? | We have paneer tikka, chicken tikka, and a vegetarian thali. Paneer tikka is mild; we can make it less spicy if you like. Would you prefer that? | stale tutor/audio events delivered: 0; engine dropped 0 stale events |

Level trajectory: t1:2(2.38) → t2:2(2.4) → t3:2(2.14) → t4:2(1.97) → t5:2(2.12) → t6:2(2.15) → t7:2(2.2) → t9:2(2.15)
