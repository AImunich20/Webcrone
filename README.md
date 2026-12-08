# Webcrone — โปรแกรมโคลนเว็บไซต์

โคลนเว็บไซต์ทั้งเว็บมาเปิดดูแบบออฟไลน์ ได้ทั้งหน้า HTML, CSS, JS, รูป, ฟอนต์, วิดีโอ, ไอคอน และไฟล์ที่ลิงก์ไว้ (pdf/zip ฯลฯ) และแก้ลิงก์ทั้งหมดให้ชี้ไปที่ไฟล์ในเครื่อง

## ติดตั้ง
```bash
pip install -r requirements.txt
# ถ้าเว็บสร้างด้วย JavaScript (React/Vue/SPA):
pip install playwright && playwright install chromium
```

## ใช้งาน
```bash
python3 webclone.py https://example.com                     # โคลนทั้งเว็บ
python3 webclone.py https://example.com -d 0                # หน้าเดียว
python3 webclone.py https://example.com -d 2 -m 100         # ลึก 2 ชั้น สูงสุด 100 หน้า
python3 webclone.py https://example.com --render            # เว็บ JavaScript
python3 webclone.py https://example.com --sitemap --zip     # อ่าน sitemap + บีบอัด zip
python3 webclone.py https://example.com --exclude '/tag/' --delay 0.5
```
เสร็จแล้วเปิด `<โฟลเดอร์>/index.html` ในเบราว์เซอร์

## ตัวเลือกที่ใช้บ่อย
| ตัวเลือก | ความหมาย |
|---|---|
| `-o DIR` | โฟลเดอร์ปลายทาง |
| `-d N` | ความลึกของลิงก์ (-1 = ไม่จำกัด) |
| `-m N` | จำนวนหน้าสูงสุด |
| `-w N` | ดาวน์โหลดพร้อมกัน N งาน (ค่าเริ่มต้น 8) |
| `--render` | ใช้เบราว์เซอร์จริงรัน JS ก่อนบันทึก |
| `--subdomains` | ตามลิงก์ไปซับโดเมนด้วย |
| `--no-external-assets` | ไม่ดึงไฟล์จาก CDN/โดเมนอื่น |
| `--include / --exclude REGEX` | กรอง URL |
| `--cookie "..."` | ใช้คุกกี้ของคุณเองสำหรับหน้าที่ต้องล็อกอิน |
| `--ignore-robots` | ไม่สนใจ robots.txt |
| `--max-size N` | ข้ามไฟล์ที่ใหญ่กว่า N MB |

ดูทั้งหมด: `python3 webclone.py -h`

## ข้อจำกัด
- โคลนได้เฉพาะสิ่งที่เบราว์เซอร์มองเห็น (หน้าบ้าน) — โค้ดฝั่งเซิร์ฟเวอร์ ฐานข้อมูล และ API จะไม่ได้มา
- ฟอร์ม, ระบบค้นหา, ล็อกอิน, ตะกร้าสินค้า จะไม่ทำงานในตัวโคลน
- URL ที่ JavaScript สร้างขึ้นตอนรัน อาจไม่ถูกดาวน์โหลด (ลองใช้ `--render`)
- URL ที่ดาวน์โหลดไม่สำเร็จจะบันทึกไว้ใน `_failed.txt`
- ใช้กับเว็บของคุณเองหรือเว็บที่ได้รับอนุญาต และเคารพลิขสิทธิ์/เงื่อนไขการใช้งานของเว็บนั้น
