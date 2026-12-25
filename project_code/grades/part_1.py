# Student Grade Book (Beginner project) - code up to Part 1 of 4

# ===== NEW IN PART 1 (today's code) =====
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
