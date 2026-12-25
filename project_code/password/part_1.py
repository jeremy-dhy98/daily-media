# Password Strength Checker (Beginner project) - code up to Part 1 of 3

# ===== NEW IN PART 1 (today's code) =====
# Password Strength Checker - Part 1: length check
password = "Python2026!"      # simulated: input("Choose a password: ")
min_length = 8

length_ok = len(password) >= min_length
print(f"Password length: {len(password)}")
print(f"Long enough ({min_length}+ characters): {length_ok}")
