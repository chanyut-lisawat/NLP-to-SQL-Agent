# วิเคราะห์ข้อที่ผิด — STS eval (agent, deepseek-v4.1-flash)

*ฉบับแก้ไข 2026-12-12 แทนฉบับแรก (commit 628424d) ซึ่งจัดกลุ่มโดยโทษเฉลยมากเกินไป และสรุปจากการรันรอบเดียว*

> **สรุปสั้น**
> - ตัวให้คะแนนที่แก้แล้วกับเฉลยที่แก้แล้ว (commit fa7fab7) ให้ strict เฉลี่ย **0.613** (0.568–0.649, 3 รอบ) และ relaxed 0.703
>   clarification และ refusal ผ่าน 4/4 ทุกรอบ
> - guard ตรวจรูปร่างคำตอบแบบแจกแจง กับกฎ "นักเรียนปัจจุบันต้องอยู่ในโรงเรียน ACTIVE" ใน hints (commit 83578c4)
>   ทำให้ strict **ลดลง** เหลือ 0.523 (0.514–0.541) ซึ่งเกินช่วง noise จึง revert ออกแล้ว
> - ตัวเลขประมาณ 0.84 ในฉบับแรกผิด เพราะนับข้อที่ระบบไม่ทำตาม profile ว่าเป็นความผิดของเฉลย

## ข้อมูล

| ชุด | commit | ไฟล์ผล | strict แต่ละรอบ | strict เฉลี่ย | relaxed เฉลี่ย |
|---|---|---|---|---|---|
| ก่อน | fa7fab7 | `error_analysis_before_run{1,2,3}.json` | 0.649 / 0.568 / 0.622 | 0.613 | 0.703 |
| หลัง | 83578c4 | `error_analysis_after_run{1,2,3}.json` | 0.541 / 0.514 / 0.514 | 0.523 | 0.640 |

ทุกรอบใช้ `--engine agent` บนคำถาม SQL 37 ข้อของ `eval/benchmark_sts.json` (ฉบับหลัง fa7fab7)
เฉลยฉบับก่อนแก้เก็บไว้ที่ `eval/benchmark_sts.pre-error-analysis.json`

## สิ่งที่แก้ใน fa7fab7 (เก็บไว้)

- **ตัวให้คะแนน:** strict ไม่สนลำดับคอลัมน์ เพราะ Consumer อ่านคอลัมน์ตามชื่อ
  relaxed ยอมให้คอลัมน์ต่างกันได้ 1 คอลัมน์ (เพิ่มป้ายชื่อ หรือตัด id) แต่ค่าที่เหลือต้องตรงกันทุกแถว
- **คำถามที่เขียนไม่ตรงกับเฉลย (2):**
  - `paraphrase_10`: เปลี่ยนเป็นถามรายเดือนตามเฉลย
  - `regression_case_flag_reasons`: ตัดคำว่า "ที่เปิดอยู่" ออก
- **เฉลยที่ผิด (1):** `novel_02` เปลี่ยนตัวหารเป็นนักเรียนปัจจุบันทุกคน (LEFT JOIN)
- **เฉลยนักเรียนปัจจุบัน 9 ข้อ:** เพิ่มการกรองโรงเรียน ACTIVE ให้ตรงกับเฉลยข้ออื่น
  ยืนยันบน STS แล้วว่าผลลัพธ์ไม่เปลี่ยน

## ข้อที่ยังผิดทุกรอบ (ชุด "ก่อน")

| กลุ่ม | id | สาเหตุ |
|---|---|---|
| คำตอบถูก แต่คอลัมน์ต่างจากเฉลย | `attendance_absence_by_weekday`, `paraphrase_04`, `novel_02` | ระบบเพิ่มป้ายชื่อหรือคอลัมน์ประกอบ |
| ระบบไม่ทำตามกฎที่ profile เขียนไว้แล้ว | `regression_risk_factors`, `regression_case_count_school_province`, `paraphrase_08` | `table_notes` กำหนดให้มี `recorded_signal_count`; ตัวอย่างแยก resolved/unresolved; ใช้ `room_code` แทน `room_name` |
| กฎที่ยังไม่มีใครตัดสิน | `student_current_classroom_occupancy_summary_by_school`, `novel_04` | นับห้องว่างหรือไม่; ปัดทศนิยม 1 หรือ 2 ตำแหน่ง |
| ยังไม่ได้วิเคราะห์รายข้อ | `paraphrase_10`, `novel_03`, `novel_05`, `novel_09` | `novel_03` ได้รับผลจากข้อมูล STS ที่เปลี่ยนไปหลัง 2026-10-28 |

ข้อที่ผ่านบางรอบ (`student_current_count_by_grade`, `case_count_by_workflow_status`,
`attendance_classrooms_below_rate_threshold`, `regression_home_visit_absence`, `regression_referrals_by_agency`)
เป็น noise ของโมเดลมากกว่าข้อผิดพลาดเชิงระบบ

## บทเรียนจาก 83578c4

- **ปัญหาที่ guard ตั้งใจแก้เกิดซ้ำไม่ได้:** 3 ข้อที่เคยได้ query สำรวจเป็นคำตอบ ในชุด "ก่อน" ผ่าน strict 7 ใน 9 ครั้ง
  อีก 2 ครั้งผ่าน relaxed ความผิดในรอบตุลาคมจึงเป็นความบังเอิญของรอบนั้น
- **กฎใน hints เปลี่ยนรูปร่างคำตอบของข้ออื่น:** `student_current_count_by_grade` ดีขึ้นจาก 1/3 เป็น 3/3
  แต่ `novel_08`, `regression_high_risk_opened_province` และ `regression_province_concern_ranking` ลดจาก 3/3 เป็น 1/3
- แยกไม่ได้ว่าข้อไหนเสียเพราะ guard หรือเพราะ hints เพราะ eval ไม่ได้บันทึก tool transcript

## ข้อสรุปสำหรับขั้นต่อไป

1. ห้ามตัดสินการแก้ใดๆ จากการรันรอบเดียว ต้องรันอย่างน้อย 3 รอบแล้วเทียบช่วง min–max
2. การเพิ่มกฎใน hints เพื่อแก้ข้อเดียวมีผลข้างเคียงกับข้ออื่นเสมอ ควรหยุดจูน STS รายข้อ
   แล้ววัดความ general ด้วย datasource ที่สอง และคำถามที่ไม่เคยเห็น
3. ถ้าจะแก้ agent อีก ให้ eval บันทึก tool transcript ก่อน เพื่อให้รู้ว่าการเปลี่ยนแปลงไปมีผลที่จุดไหน
