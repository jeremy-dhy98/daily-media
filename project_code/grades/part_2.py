# Student Grade Book (Beginner project) - code up to Part 2 of 4

# ===== RECAP: built in Part 1 =====
# Student Grade Book - Part 1: dictionary of scores and an average() function
gradebook = {
    "Amina": [88, 92, 79],
    "Brian": [65, 70, 58],
    "Chloe": [95, 98, 91],
}

def average(scores):
    return sum(scores) / len(scores)

for student, scores in gradebook.items():
    print(f"{student:<6} average: {average(scores):.1f}")

# ===== NEW IN PART 2 (today's code) =====
# Student Grade Book - Part 2: letter grades
def letter_grade(avg):
    if avg >= 90:
        return "A"
    elif avg >= 80:
        return "B"
    elif avg >= 70:
        return "C"
    elif avg >= 60:
        return "D"
    else:
        return "F"

print("\nReport card")
for student, scores in gradebook.items():
    avg = average(scores)
    print(f"{student:<6} {avg:>5.1f}  grade {letter_grade(avg)}")
