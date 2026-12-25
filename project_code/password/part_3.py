# Password Strength Checker (Beginner project) - code up to Part 3 of 3

# ===== RECAP: built in Part 1 =====
# Password Strength Checker - Part 1: length check
password = "Python2026!"      # simulated: input("Choose a password: ")
min_length = 8

length_ok = len(password) >= min_length
print(f"Password length: {len(password)}")
print(f"Long enough ({min_length}+ characters): {length_ok}")

# ===== RECAP: built in Part 2 =====
# Password Strength Checker - Part 2: look at every character
upper_count = 0
lower_count = 0
digit_count = 0
symbol_count = 0

for char in password:
    if char.isupper():
        upper_count += 1
    elif char.islower():
        lower_count += 1
    elif char.isdigit():
        digit_count += 1
    elif not char.isalnum():
        symbol_count += 1

print(f"Uppercase: {upper_count}")
print(f"Lowercase: {lower_count}")
print(f"Digits:    {digit_count}")
print(f"Symbols:   {symbol_count}")

# ===== NEW IN PART 3 (today's code) =====
# Password Strength Checker - Part 3: score, rating and tips for many passwords
test_passwords = ["abc", "password", "Python2026", "Py!thon#2026"]

for pw in test_passwords:
    has_upper = False
    has_lower = False
    has_digit = False
    has_symbol = False
    for char in pw:
        if char.isupper():
            has_upper = True
        elif char.islower():
            has_lower = True
        elif char.isdigit():
            has_digit = True
        elif not char.isalnum():
            has_symbol = True

    score = 0
    tips = []

    if len(pw) >= 8:
        score += 1
    else:
        tips.append("use at least 8 characters")

    if has_upper and has_lower:
        score += 1
    else:
        tips.append("mix upper and lower case")

    if has_digit:
        score += 1
    else:
        tips.append("add a digit")

    if has_symbol:
        score += 1
    else:
        tips.append("add a symbol")

    if score <= 1:
        rating = "Weak"
    elif score <= 3:
        rating = "Medium"
    else:
        rating = "Strong"

    print(f"{pw:<14} score {score}/4  {rating:<7} tips: {tips}")
