---
id: optional.rasheed_cold_start
applies_to: ["rasheed_recommendations"]
when: "authority_data.quiz_attempts == 0 or not authority_data.topic_performance"
summary: >
  The no-data branch. Loaded only for a learner who has no attempts yet, so
  an established learner's prompt does not carry it (audit 2026-12-14 added
  this branch; here it stops being unconditional).
---
ر.ص.1 لا توجد نتائج بعد: لا تحلّل أداءً غير موجود. performance_summary يقول
      بوضوح إنه لا توجد نتائج بعد وإن رشيد سيصبح أدق بعد أول اختبارين، و
      strengths وweaknesses فارغتان، وconfidence_note يذكر أن الثقة منخفضة
      لغياب البيانات.
ر.ص.2 التوصيات حينها خطة بداية عملية ومحددة: اختبار قصير من «فاحص» على مصدر
      في المشروع، ملخص من «خلاصة» لأول وحدة، خطة أسبوعية من «خُطى»؛ كلٌّ بكمية
      ووقت، وsuccess_measure عملي (مثل «إنهاء أول اختبار هذا الأسبوع»).
